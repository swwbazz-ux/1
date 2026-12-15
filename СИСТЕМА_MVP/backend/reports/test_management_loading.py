from datetime import date, timedelta
from io import BytesIO
from operator import itemgetter

from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from openpyxl import load_workbook
from references.models import (
    DumpPoint,
    Equipment,
    EquipmentModel,
    EquipmentType,
    RockType,
    TruckCapacityRule,
)
from shifts.models import EmployeeShift
from trips.models import Trip, TripClientAction, TripStatus
from users.models import Employee, EmployeeAccess, Role

from .shift_analytics import build_excavator_dynamics
from .test_management_shift_history import _at


class ManagementLoadingTests(TestCase):
    @staticmethod
    def access(code, name):
        role, _ = Role.objects.get_or_create(code=code, defaults={'name': code})
        return EmployeeAccess.objects.create(
            employee=Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE),
            role=role, status=EmployeeAccess.Status.ACTIVATED,
        )

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse('management_loading')
        cls.manager = cls.access('manager', 'Руководитель')
        cls.operator = Employee.objects.create(full_name='Машинист', status=Employee.Status.ACTIVE)
        cls.machine = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='Cat-9',
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        model = EquipmentModel.objects.create(equipment_type=truck_type, name='БелАЗ', body_volume_m3='39.25')
        cls.truck = Equipment.objects.create(equipment_type=truck_type, model=model, garage_number='43')
        cls.rock = RockType.objects.create(name='Руда')
        cls.other = RockType.objects.create(name='Вскрыша')
        cls.point = DumpPoint.objects.create(name='Отвал')
        TruckCapacityRule.objects.create(equipment_model=model, rock_type=cls.rock, volume_m3='37.65')

    def login(self, access):
        session = self.client.session
        session['employee_access_id'] = access.pk
        session.save()

    def setUp(self):
        self.login(self.manager)

    def page(self, start='2026-11-26', end='2026-11-26', **params):
        return self.client.get(self.url, {'date_from': start, 'date_to': end, **params})

    def shift(self, kind, opened, employee=None, machine=None):
        return EmployeeShift.objects.create(
            employee=employee or self.operator, equipment=machine or self.machine, shift_type=kind,
            opened_at=opened, closed_at=opened + timedelta(hours=12),
        )

    def trip(self, volume='10.00', **fields):
        return Trip.objects.create(**{
            'excavator': self.machine, 'truck': self.truck, 'rock_type': self.rock, 'dump_point': self.point,
            'volume_m3': volume, 'status': TripStatus.COMPLETED, **fields,
        })

    def test_only_active_manager_can_follow_the_tab(self):
        self.assertEqual(self.url, '/reports/management/loading/')
        login = reverse('login', query={'form': '1', 'next': self.url})
        self.assertRedirects(Client().get(self.url), login, fetch_redirect_response=False)
        tab = 'data-management-tab="loading"'
        self.assertContains(self.client.get(reverse('management_dashboard')), tab)
        response = self.page()
        self.assertContains(response, tab)
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(response.context['loading']['rows'], [])
        self.assertEqual(response.context['loading']['machines'][self.machine.pk], 'Cat-9')
        self.assertEqual(self.client.post(self.url).status_code, 405)
        observer = RequestFactory().get(self.url)
        observer.session = self.client.session
        observer.observer_mode = True
        self.assertEqual(resolve(self.url).func(observer).status_code, 403)
        EmployeeAccess.objects.filter(pk=self.manager.pk).update(status=EmployeeAccess.Status.BLOCKED)
        self.assertEqual(self.page().status_code, 403)
        for code in ('dispatcher', 'site_manager', 'admin'):
            with self.subTest(role=code):
                self.login(self.access(code, code))
                self.assertEqual(self.page().status_code, 403)
                if code == 'admin':
                    self.assertNotContains(self.client.get(reverse('management_dashboard')), tab)

    def test_invalid_period_shows_errors_instead_of_substituting_a_different_period(self):
        for start, end in (
            ('2026-11-27', '2026-11-26'), ('', '2026-11-26'),
            ('2026-11-26', '2026-11-31'), ('2026-11-26', '9999-12-31'),
        ):
            with self.subTest(start=start, end=end):
                response = self.page(start, end)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['form'].errors)
                self.assertIsNone(response.context['loading'])

    def test_both_assigned_shifts_reconcile_with_dynamics_and_ignore_receipt_replays(self):
        day = self.shift('day', _at(26, 6, 40))
        night = self.shift('night', _at(27, 0, 10))
        self.trip('11.11', loading_shift=day, completed_at=_at(26, 19, 20))
        self.trip('11.11', loading_shift=day, completed_at=_at(26, 19, 30))
        late = self.trip('23.45', loading_shift=night, loaded_at=_at(27, 2),
                         completed_at=_at(27, 8), is_carryover=True, rock_type=self.other)
        for key in ('load', 'replay'):
            TripClientAction.objects.create(
                trip=late, actor=self.operator, action_type='truck_loaded', client_action_id=key,
            )
        for status in (TripStatus.CANCELLED, TripStatus.ACTIVE):
            self.trip(loading_shift=night, status=status)
        loading = self.page().context['loading']
        self.assertEqual(loading['machines'][self.machine.pk], 'Cat-9')
        self.assertEqual(loading['rocks'], {self.rock.pk: 'Руда', self.other.pk: 'Вскрыша'})
        fields = itemgetter('machine_id', 'rock_id', 'period', 'shift_type', 'volume_hundredths', 'count', 'missing')
        self.assertCountEqual(map(fields, loading['rows']), [
            (self.machine.pk, self.rock.pk, '2026-11-26', 'day', 2222, 2, 0),
            (self.machine.pk, self.other.pk, '2026-11-26', 'night', 2345, 1, 0),
        ])
        for row in loading['rows']:
            self.assertIsInstance(row['volume_hundredths'], int)
            workday = date.fromisoformat(row['period'])
            dynamics = build_excavator_dynamics(workday, workday, shift_type=row['shift_type'])
            self.assertEqual(row['volume_hundredths'], dynamics['total_volume'] * 100)
            self.assertEqual(row['count'], dynamics['trip_count'])

    def test_unlinked_trips_use_production_dates_and_both_endpoints(self):
        self.trip('90', completed_at=_at(25, 6, 59))
        self.trip('12', completed_at=_at(25, 7), loaded_at=_at(25, 6, 58))
        self.trip('13', completed_at=_at(26, 19))
        trip = self.trip('14', status=TripStatus.UNCONTROLLED)
        Trip.objects.filter(pk=trip.pk).update(created_at=_at(27, 6, 59))
        self.trip('91', completed_at=_at(27, 7))
        rows = self.page('2026-11-25', '2026-11-26').context['loading']['rows']
        self.assertCountEqual(map(itemgetter('period', 'shift_type', 'count', 'volume_hundredths'), rows), [
            ('2026-11-25', 'day', 1, 1200), ('2026-11-26', 'night', 2, 2700),
        ])

    def test_unfinished_loads_use_rule_then_body_but_never_override_zero_or_fill_completed(self):
        shift = self.shift('day', _at(26, 7))
        no_model = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='10')
        self.trip(None, loading_shift=shift, status=TripStatus.LOADED_WAITING_UNLOAD)
        self.trip('0', loading_shift=shift, status=TripStatus.UNCONTROLLED)
        self.trip(None, loading_shift=shift, planned_volume_m3=50)
        self.trip(None, loading_shift=shift, rock_type=self.other, status=TripStatus.UNCONTROLLED)
        self.trip(None, loading_shift=shift, truck=no_model, rock_type=self.other, status=TripStatus.UNCONTROLLED)
        rows = self.page().context['loading']['rows']
        self.assertCountEqual(map(itemgetter('rock_id', 'volume_hundredths', 'count', 'missing'), rows), [
            (self.rock.pk, 3765, 3, 1), (self.other.pk, 3925, 2, 1),
        ])

    def test_monthly_periods_start_after_62_inclusive_days(self):
        for day in (25, 26):
            self.trip('1.01', completed_at=_at(day, 9))
        self.trip('2.34', completed_at=_at(30, 7).replace(month=10))
        daily = self.page('2026-10-01', '2026-12-01').context['loading']['rows']
        self.assertCountEqual([row['period'] for row in daily], ['2026-10-30', '2026-11-25', '2026-11-26'])
        monthly = self.page('2026-10-01', '2026-12-02').context['loading']['rows']
        self.assertCountEqual(map(itemgetter('period', 'volume_hundredths', 'count'), monthly), [
            ('2026-10', 234, 1), ('2026-11', 202, 2),
        ])

    def test_archived_equipment_and_rock_keep_their_historical_loads(self):
        self.trip('42.10', completed_at=_at(26, 12))
        Equipment.objects.filter(pk=self.machine.pk).update(is_active=False)
        RockType.objects.filter(pk=self.rock.pk).update(is_active=False)
        loading = self.page().context['loading']
        row, = loading['rows']
        self.assertEqual(loading['machines'][row['machine_id']], 'Cat-9')
        self.assertEqual(loading['rocks'][row['rock_id']], 'Руда')
        self.assertEqual(row['volume_hundredths'], 4210)

    def test_xlsx_limits_both_sheets_to_selection_and_keeps_missing_volume_blank(self):
        second = Equipment.objects.create(equipment_type=self.machine.equipment_type, garage_number='5')
        rock = RockType.objects.create(name='=1+1')
        self.trip('14.65', completed_at=_at(26, 9), rock_type=rock)
        self.trip(None, completed_at=_at(27, 1), rock_type=rock)
        self.trip('90', completed_at=_at(26, 9), rock_type=rock, excavator=second)
        self.trip('91', completed_at=_at(26, 9), rock_type=self.rock)
        response = self.page(export='xlsx', machine=self.machine.pk, rock=rock.pk)
        self.assertEqual(response.status_code, 200)
        book = load_workbook(BytesIO(response.content))
        summary, detail = book['По породам'], book['По сменам']
        self.assertEqual(summary['B3'].data_type, 's')
        self.assertEqual(list(summary.values)[2:], [
            ('Cat-9', '=1+1', 14.65, 2, 1), ('Итого', None, 14.65, 2, 1),
        ])
        self.assertEqual(list(detail.values)[2:], [
            ('2026-11-26', 'День', 'Cat-9', '=1+1', 14.65, 1, 0),
            ('2026-11-26', 'Ночь', 'Cat-9', '=1+1', None, 1, 1),
        ])
        self.assertEqual(self.page(export='xlsx', rock='-1').status_code, 400)

    @override_settings(PORTAL_EMPLOYEE_SCOPE_PROVIDER='reports.test_management_shift_history._site_scope')
    def test_site_checks_manager_and_loading_employee_before_grouping(self):
        outside = self.access('manager', 'За пределами участка')
        own = self.shift('day', _at(26, 7))
        foreign = self.shift('night', _at(26, 19), outside.employee)
        self.trip('1', loading_shift=own)
        self.trip('2', completed_at=_at(26, 10), excavator_operator=self.operator)
        self.trip('3', completed_at=_at(26, 11), driver=self.operator, load_time_source='driver_device')
        self.trip('90', loading_shift=foreign, excavator_operator=self.operator)
        self.trip('91', completed_at=_at(26, 12), excavator_operator=outside.employee, driver=self.operator)
        self.trip('92', completed_at=_at(26, 13))
        row, = self.page().context['loading']['rows']
        self.assertEqual((row['count'], row['volume_hundredths']), (3, 600))
        self.login(outside)
        self.assertEqual(self.page().status_code, 403)

    def test_query_count_does_not_grow_with_machines_or_missing_stored_volumes(self):
        shift = self.shift('day', _at(26, 7))
        self.trip(None, loading_shift=shift, status=TripStatus.UNCONTROLLED)
        self.page()
        with CaptureQueriesContext(connection) as baseline:
            self.page()
        for i in range(8):
            machine = Equipment.objects.create(equipment_type=self.machine.equipment_type, garage_number=f'Э-{i}')
            operator = Employee.objects.create(full_name=f'Машинист {i}', status=Employee.Status.ACTIVE)
            another = self.shift('day', _at(26, 7), operator, machine)
            for _ in range(3):
                self.trip(None, excavator=machine, loading_shift=another, status=TripStatus.UNCONTROLLED)
        with self.assertNumQueries(len(baseline)):
            loading = self.page().context['loading']
        self.assertEqual(len(loading['rows']), 9)
        self.assertEqual(sum(row['volume_hundredths'] for row in loading['rows']), 25 * 3765)

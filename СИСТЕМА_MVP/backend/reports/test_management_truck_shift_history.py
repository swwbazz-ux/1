from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from shifts.models import EmployeeShift, ShiftType
from trips.models import Trip, TripClientAction, TripStatus
from users.models import Employee, EmployeeAccess, Role

from .test_management_shift_history import _at


class ManagementTruckShiftHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def access(role_code, name):
            role, _ = Role.objects.get_or_create(code=role_code, defaults={'name': role_code})
            employee = Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE)
            return EmployeeAccess.objects.create(
                role=role, employee=employee, status=EmployeeAccess.Status.ACTIVATED,
            )

        cls.manager = access('manager', 'Руководитель участка')
        cls.outsider = access('manager', 'За пределами участка')
        cls.driver = access('driver', 'Водитель с закрытым именем')
        cls.operator = access('excavator_operator', 'Машинист с закрытым именем')
        cls.admin = access('admin', 'Администратор')
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        cls.truck = Equipment.objects.create(equipment_type=truck_type, garage_number='44')
        cls.other_truck = Equipment.objects.create(equipment_type=truck_type, garage_number='52')
        cls.excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='6')
        cls.assigned = DumpPoint.objects.create(name='Западный отвал')
        cls.actual = DumpPoint.objects.create(name='Склад руды')
        cls.rock = RockType.objects.create(name='Руда', density=2)

    def login(self, access):
        session = self.client.session
        session['employee_access_id'] = access.pk
        session.save()

    def detail(self, equipment, date='2026-11-26', shift=ShiftType.NIGHT):
        return self.client.get(reverse('management_shift_history_detail', args=[equipment.pk]), {
            'date': date, 'shift_type': shift,
        })

    def shift(self, equipment, access, opened, closed, kind=ShiftType.NIGHT):
        return EmployeeShift.objects.create(
            equipment=equipment, employee=access.employee, workplace_code=access.role.code,
            shift_type=kind, opened_at=opened, closed_at=closed,
        )

    def trip(self, **overrides):
        return Trip.objects.create(**{
            'truck': self.truck, 'excavator': self.excavator, 'driver': self.driver.employee,
            'excavator_operator': self.operator.employee, 'rock_type': self.rock,
            'dump_point': self.assigned, 'assigned_dump_point': self.assigned,
            'status': TripStatus.COMPLETED, **overrides,
        })

    def test_driver_shift_has_distinct_phases_after_midnight_and_never_counts_replay(self):
        self.login(self.manager)
        driver_shift = self.shift(self.truck, self.driver, _at(26, 19, 8), _at(27, 7, 2))
        loader_shift = self.shift(self.excavator, self.operator, _at(26, 18, 54), _at(27, 7, 10))
        trip = self.trip(
            loading_shift=loader_shift, driver_control_shift=driver_shift, unloading_shift=driver_shift,
            loaded_at=_at(26, 23, 42), load_time_source='excavator_device', load_received_at=_at(27, 11, 1),
            completed_at=_at(27, 0, 17), unload_time_source='driver_device', unload_received_at=_at(27, 11, 2),
            actual_dump_point=self.actual,
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=_at(27, 11, 1))
        for sequence, action_type in enumerate(('truck_loaded', 'truck_loaded', 'trip_unloaded', 'trip_unloaded')):
            TripClientAction.objects.create(
                trip=trip, actor=self.driver.employee, action_type=action_type, client_action_id=str(sequence),
            )
        history = self.detail(self.truck)
        self.assertEqual(history.status_code, 200)
        self.assertEqual((history.context['opened'], history.context['closed']), ('26.11 19:08:00', '27.11 07:02:00'))
        self.assertEqual((history.context['sent_count'], history.context['completed_count']), (1, 1))
        events = history.context['events']
        self.assertEqual([item.kind for item in events], ['shift', 'trip', 'unload', 'shift'])
        loaded, unloaded = events[1:3]
        self.assertEqual((loaded.at, loaded.destination), (_at(26, 23, 42), self.assigned.name))
        self.assertEqual((unloaded.at, unloaded.destination), (_at(27, 0, 17), self.actual.name))
        self.assertEqual(loaded.excavator_number, '6')
        self.assertEqual(history.context['downtime_count'], 0)
        self.assertEqual(history.context['downtime_total'], '0 мин')
        for action_at in (trip.loaded_at, trip.completed_at):
            self.assertContains(history, f'data-start="{int(action_at.timestamp())}"')
        for received_at in (trip.load_received_at, trip.unload_received_at):
            self.assertNotContains(history, f'data-start="{int(received_at.timestamp())}"')
        for hidden in (self.driver.employee.full_name, self.operator.employee.full_name):
            self.assertNotContains(history, hidden)
        self.assertContains(self.detail(self.other_truck), 'Нет данных за выбранную смену.')

    def test_carryover_counts_each_phase_in_its_own_driver_shift(self):
        self.login(self.manager)
        night = self.shift(self.truck, self.driver, _at(26, 19, 3), _at(27, 7))
        day = self.shift(self.truck, self.driver, _at(27, 7, 2), _at(27, 19), ShiftType.DAY)
        self.trip(
            is_carryover=True, driver_control_shift=night, unloading_shift=day,
            loaded_at=_at(27, 6, 50), load_time_source='driver_device',
            completed_at=_at(27, 7, 12), unload_time_source='driver_device',
        )
        night_report = self.detail(self.truck).context
        day_report = self.detail(self.truck, date='2026-11-27', shift=ShiftType.DAY).context
        self.assertEqual((night_report['sent_count'], night_report['completed_count']), (1, 0))
        self.assertEqual((day_report['sent_count'], day_report['completed_count']), (0, 1))
        self.assertNotIn('unload', [event.kind for event in night_report['events']])
        unload, = (event for event in day_report['events'] if event.kind != 'shift')
        self.assertEqual((unload.kind, unload.at, unload.destination), ('unload', _at(27, 7, 12), ''))

    def test_unload_uses_original_device_time_and_receipt_only_load_stays_unplaced(self):
        self.login(self.manager)
        night = self.shift(self.truck, self.driver, _at(26, 19), _at(27, 7))
        trip = self.trip(
            driver_control_shift=night, unloading_shift=night,
            loaded_at=_at(27, 0, 11), load_time_source='server_receipt',
            completed_at=_at(27, 2, 45), unload_time_source='driver_device',
        )
        OfflineFieldEvent.objects.create(
            event_id='driver-clock-was-replaced', event_type='driver.trip.unloaded', trip=trip,
            actor=self.driver.employee, access=self.driver, role_code='driver', shift=night,
            device_id='history-test', sequence=1, occurred_at=_at(26, 9), received_at=trip.completed_at,
            status=OfflineFieldEventStatus.ACCEPTED, result_payload={'time_source': 'server_receipt'},
        )
        response = self.detail(self.truck)
        phases = [event for event in response.context['events'] if event.kind in ('trip', 'unload')]
        self.assertCountEqual([(event.kind, event.at) for event in phases], [
            ('trip', None), ('unload', _at(26, 9)),
        ])
        self.assertContains(response, f'data-received-at="{int(trip.loaded_at.timestamp())}"')
        for received_at in (trip.loaded_at, trip.completed_at):
            self.assertNotContains(response, f'data-start="{int(received_at.timestamp())}"')
        self.assertContains(response, '27.11 02:45:00')
        self.assertContains(response, '26.11 09:00:00')

    def test_only_registered_downtime_on_selected_truck_counts(self):
        self.login(self.manager)
        self.shift(self.truck, self.driver, _at(26, 19), _at(27, 7))
        reason = DowntimeReason.objects.create(name='Замена колеса')
        for machine, start, end in (
            (self.truck, _at(26, 23, 57), _at(27, 0, 12)),
            (self.other_truck, _at(27, 1), _at(27, 3)),
        ):
            DowntimeEvent.objects.create(equipment=machine, reason=reason, started_at=start, ended_at=end)
        report = self.detail(self.truck)
        self.assertEqual((report.context['downtime_count'], report.context['downtime_total']), (1, '15 мин'))
        self.assertContains(report, reason.name)

    def test_prepopulated_actual_point_does_not_confirm_unloading(self):
        self.login(self.manager)
        night = self.shift(self.truck, self.driver, _at(26, 19), _at(27, 7))
        for index, status in enumerate((
            TripStatus.LOADED_WAITING_UNLOAD, TripStatus.UNCONTROLLED, TripStatus.CANCELLED,
        )):
            self.trip(
                status=status, driver_control_shift=night, loaded_at=_at(26, 22, index),
                load_time_source='driver_device', actual_dump_point=self.actual,
            )
        response = self.detail(self.truck)
        self.assertEqual(response.context['completed_count'], 0)
        self.assertNotIn('unload', [event.kind for event in response.context['events']])
        self.assertNotContains(response, self.actual.name)

    @override_settings(PORTAL_EMPLOYEE_SCOPE_PROVIDER='reports.test_management_shift_history._site_scope')
    def test_direct_truck_route_requires_manager_and_checks_each_truck_and_trip_against_site(self):
        self.shift(self.truck, self.driver, _at(26, 19), _at(27, 7))
        outside = self.shift(self.other_truck, self.outsider, _at(26, 19), _at(27, 7))
        outside.workplace_code = 'driver'
        outside.save(update_fields=['workplace_code'])
        self.trip(
            truck=self.other_truck, driver=self.outsider.employee, driver_control_shift=outside,
            unloading_shift=outside, loaded_at=_at(26, 22), load_time_source='driver_device',
        )
        self.trip(driver=self.outsider.employee, loaded_at=_at(26, 23, 41), load_time_source='driver_device')
        path = reverse('management_shift_history_detail', args=[self.truck.pk])
        self.assertRedirects(self.client.get(path), reverse('login'), fetch_redirect_response=False)
        for access in (self.driver, self.admin, self.outsider):
            with self.subTest(role=access.role.code, employee=access.employee_id):
                self.login(access)
                self.assertEqual(self.detail(self.truck).status_code, 403)
        self.login(self.manager)
        self.assertEqual(self.client.post(path).status_code, 405)
        self.assertEqual(self.detail(self.other_truck).status_code, 404)
        result = self.detail(self.truck)
        self.assertEqual(result.context['sent_count'], 0)
        self.assertNotContains(result, '23:41')
        listing = self.client.get(reverse('management_shift_history'), {'date': '2026-11-26', 'shift_type': 'night'})
        self.assertContains(listing, 'Самосвал №44')
        self.assertNotContains(listing, 'Самосвал №52')

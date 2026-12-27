from datetime import datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.test import RequestFactory, TestCase
from django.utils import timezone
from django.utils.html import escape
from openpyxl import load_workbook

from core.models import bump_operational_state
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, EquipmentModel, EquipmentType, RockType, TruckCapacityRule
from shifts.models import EmployeeShift, EquipmentPlanGroup, ShiftPlan
from shifts.services import shift_plan_totals_for_dates
from trips.models import Trip, TripClientAction, TripStatus
from users.models import Employee, EmployeeAccess, Role

from .dispatcher_shift_forms import build_dispatcher_shift_report
from .hourly_grid import build_hourly_grid
from .hourly_max import build_hourly_max
from .shift_analytics import (
    build_excavator_dynamics,
    build_shift_analytics,
    load_shift_analytics_data,
)
from .views import (
    build_mechanic_downtime_rows,
    dispatcher_downtime_filters,
    dispatcher_downtime_queryset,
    dispatcher_mining_filters,
    dispatcher_mining_trip_queryset,
    dispatcher_reports_context,
    dispatcher_shift_downtime_rows,
    dispatcher_shift_log_filters,
    dispatcher_shift_trip_rows,
    downtime_daily_summary,
    management_dashboard_context,
    management_dynamics_report_context,
    shift_analytics_report_context,
)


class DowntimeReportCriticalFilterTests(TestCase):
    """Экран отчёта по простоям (reports/downtimes/) показывает фильтр «Критичность»,
    но фактическая фильтрация живёт не в apply_downtime_report_filters (она работает
    с queryset), а в downtime_report_context — по вычисленному row['is_critical'].
    Раньше это было видно только по неиспользуемой переменной в первой функции;
    здесь закрепляем поведение на уровне HTTP-ответа, чтобы регрессия была видна
    сразу, а не через линтер."""

    def setUp(self):
        self.admin_role = Role.objects.create(code='admin', name='Администратор')
        self.admin = Employee.objects.create(full_name='Администратор отчётов')
        self.admin_access = EmployeeAccess.objects.create(
            employee=self.admin,
            role=self.admin_role,
            access_code='900001',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        session = self.client.session
        session['employee_access_id'] = self.admin_access.id
        session.save()

        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='ЭКС-1')

        # is_critical=True без привязанного equipment_state даёт effective-состояние
        # 'breakdown' (см. downtimes.defaults.infer_downtime_reason_state_code),
        # а это входит в RED_DOWNTIME_STATE_CODES — то есть reason читается как красный.
        self.critical_reason = DowntimeReason.objects.create(
            name='Тестовая поломка узла',
            is_critical=True,
        )
        self.normal_reason = DowntimeReason.objects.create(
            name='Тестовое ожидание погрузки',
            is_critical=False,
        )
        now = timezone.now()
        self.critical_event = DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=self.critical_reason,
            started_at=now - timedelta(hours=2),
            ended_at=now - timedelta(hours=1),
        )
        self.normal_event = DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=self.normal_reason,
            started_at=now - timedelta(hours=2),
            ended_at=now - timedelta(hours=1),
        )

    def test_critical_filter_yes_returns_only_critical_events(self):
        response = self.client.get(reverse('downtime_report'), {'critical': 'yes'})
        self.assertEqual(response.status_code, 200)
        reason_ids = {row['reason'].id for row in response.context['rows']}
        self.assertIn(self.critical_reason.id, reason_ids)
        self.assertNotIn(self.normal_reason.id, reason_ids)
        self.assertEqual(response.context['critical_count'], 1)
        self.assertEqual(response.context['total_count'], 1)

    def test_used_archived_reason_remains_selectable_in_report(self):
        self.normal_reason.is_active = False
        self.normal_reason.save(update_fields=['is_active'])
        unused = DowntimeReason.objects.create(name='Убранная причина без простоев', is_active=False)
        response = self.client.get(reverse('downtime_report'), {'reason': self.normal_reason.pk})
        self.assertContains(response, f'{self.normal_reason.name} (в архиве)')
        self.assertNotContains(response, unused.name)
        self.assertEqual([row['reason'].pk for row in response.context['rows']], [self.normal_reason.pk])

    def test_critical_filter_no_returns_only_normal_events(self):
        response = self.client.get(reverse('downtime_report'), {'critical': 'no'})
        self.assertEqual(response.status_code, 200)
        reason_ids = {row['reason'].id for row in response.context['rows']}
        self.assertIn(self.normal_reason.id, reason_ids)
        self.assertNotIn(self.critical_reason.id, reason_ids)
        self.assertEqual(response.context['critical_count'], 0)
        self.assertEqual(response.context['total_count'], 1)

    def test_critical_filter_unset_returns_both_events(self):
        response = self.client.get(reverse('downtime_report'))
        self.assertEqual(response.status_code, 200)
        reason_ids = {row['reason'].id for row in response.context['rows']}
        self.assertIn(self.critical_reason.id, reason_ids)
        self.assertIn(self.normal_reason.id, reason_ids)
        self.assertEqual(response.context['critical_count'], 1)
        self.assertEqual(response.context['total_count'], 2)


class ManagementDashboardPlanTests(TestCase):
    def test_management_dashboard_uses_manual_shift_plan_without_trips(self):
        role = Role.objects.create(code='manager', name='Руководство')
        employee = Employee.objects.create(full_name='Руководитель')
        access = EmployeeAccess.objects.create(
            employee=employee,
            role=role,
            access_code='6000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        ShiftPlan.objects.create(
            date='2026-07-04',
            shift_type='day',
            name='План дневной смены',
            plan_volume_m3='2500.00',
            is_active=True,
        )
        request = RequestFactory().get('/reports/management/?date=2026-07-04')

        context = management_dashboard_context(request, access)

        self.assertEqual(context['daily_plan_total'], Decimal('2500.00'))
        self.assertEqual(context['daily_plan_source'], 'из сменных планов админки')
        self.assertEqual(context['daily_total_volume'], 0)
        self.assertEqual(context['daily_plan_completion_percent'], Decimal('0.0'))

    def test_management_dashboard_loads_seven_day_plans_in_one_batch(self):
        selected_date = datetime(2026, 7, 26).date()
        dates = [
            selected_date - timedelta(days=day_offset)
            for day_offset in range(6, -1, -1)
        ]
        for index, plan_date in enumerate(dates, start=1):
            ShiftPlan.objects.create(
                date=plan_date,
                shift_type='day',
                name=f'План {plan_date:%Y-%m-%d}',
                plan_volume_m3=Decimal(index * 100),
                is_active=True,
            )

        with CaptureQueriesContext(connection) as plan_queries:
            totals_by_date = shift_plan_totals_for_dates(dates)

        self.assertEqual(len(plan_queries), 2)
        self.assertEqual(
            [totals_by_date[plan_date]['volume_m3'] for plan_date in dates],
            [Decimal(index * 100) for index in range(1, 8)],
        )


class ProductionConsumerContractTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.control_instant = datetime(2026, 7, 23, 15, 30, tzinfo=dt_timezone.utc)
        self.production_date = self.control_instant.astimezone(
            timezone.get_fixed_timezone(10 * 60)
        ).date() - timedelta(days=1)
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            garage_number='Э-КОНТРАКТ',
        )
        self.truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            garage_number='С-КОНТРАКТ',
        )
        self.rock = RockType.objects.create(name='Руда контракта')
        self.dump_point = DumpPoint.objects.create(name='ККД контракта')
        self.reason = DowntimeReason.objects.create(
            name='Простой контракта',
            equipment_type=self.excavator_type,
        )

    def test_control_instant_uses_previous_production_date_in_all_default_consumers_and_plans(self):
        request = self.factory.get('/reports/')
        instant_representations = (
            self.control_instant,
            self.control_instant.astimezone(timezone.get_fixed_timezone(4 * 60)),
            self.control_instant.astimezone(timezone.get_fixed_timezone(10 * 60)),
        )
        for instant in instant_representations:
            with self.subTest(instant=instant), patch(
                'core.production_time.timezone.now',
                return_value=instant,
            ), patch('django.utils.timezone.now', return_value=instant):
                self.assertEqual(dispatcher_mining_filters(request)['date'], self.production_date)
                self.assertEqual(dispatcher_downtime_filters(request)['date'], self.production_date)
                self.assertEqual(dispatcher_shift_log_filters(request)['date'], self.production_date)
                self.assertEqual(
                    shift_analytics_report_context(request)['date_value'],
                    self.production_date.isoformat(),
                )
                dynamics = management_dynamics_report_context(request)
                self.assertEqual(dynamics['date_to_value'], self.production_date.isoformat())

        with patch('core.production_time.timezone.now', return_value=self.control_instant), patch(
            'django.utils.timezone.now',
            return_value=self.control_instant,
        ):
            group = EquipmentPlanGroup.objects.create(
                code='production-contract',
                name='Плановая группа контракта',
                plan_value='10.00',
            )
            plan = ShiftPlan.objects.create(name='Сменный план контракта')

        self.assertEqual(group.active_from, self.production_date)
        self.assertEqual(plan.date, self.production_date)

    def test_control_instant_is_in_previous_production_date_reports(self):
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='31.00',
            completed_at=self.control_instant,
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=self.reason,
            started_at=self.control_instant,
        )
        request = self.factory.get('/reports/', {'date': self.production_date.isoformat()})

        mining_filters = dispatcher_mining_filters(request)
        downtime_filters = dispatcher_downtime_filters(request)
        log_filters = dispatcher_shift_log_filters(request)

        self.assertEqual(dispatcher_mining_trip_queryset(mining_filters).count(), 1)
        self.assertEqual(dispatcher_downtime_queryset(downtime_filters).count(), 1)
        self.assertEqual(len(dispatcher_shift_downtime_rows(log_filters)), 1)
        self.assertEqual(len(dispatcher_shift_trip_rows(log_filters)), 1)

    def test_downtime_daily_summary_uses_production_date_after_midnight(self):
        rows = [{
            'started_at': self.control_instant,
            'ended_at': self.control_instant + timedelta(hours=1),
            'is_critical': False,
            'duration_hours': Decimal('1.00'),
        }]

        summary = downtime_daily_summary(rows)

        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]['date'], self.production_date)


class ReportSemanticsRegressionTests(TestCase):
    def setUp(self):
        self.role = Role.objects.create(code='dispatcher', name='Диспетчер')
        self.employee = Employee.objects.create(full_name='Диспетчер отчетов')
        self.access = EmployeeAccess.objects.create(
            employee=self.employee,
            role=self.role,
            access_code='500100',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            garage_number='Э-1',
        )
        self.truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            garage_number='10',
        )
        self.rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        self.dump_point = DumpPoint.objects.create(name='ККД')
        self.selected_date = timezone.localdate()
        self.event_at = timezone.make_aware(
            datetime.combine(self.selected_date, time(10, 0)),
            timezone.get_current_timezone(),
        )

    def test_mechanic_block_excludes_refueling_and_includes_mechanical_reason(self):
        mechanical, _ = DowntimeReason.objects.update_or_create(
            name='Ремонт',
            defaults={'equipment_type': self.excavator_type, 'show_for_mechanic': True},
        )
        refueling, _ = DowntimeReason.objects.update_or_create(
            name='Заправка',
            defaults={'equipment_type': self.excavator_type, 'show_for_mechanic': False},
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=mechanical,
            started_at=self.event_at,
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=refueling,
            started_at=self.event_at,
        )

        rows = build_mechanic_downtime_rows(self.selected_date)

        self.assertEqual([row['reason'].name for row in rows], ['Ремонт'])

    def test_management_risks_only_count_current_open_contracts(self):
        mechanical, _ = DowntimeReason.objects.update_or_create(
            name='Ремонт',
            defaults={'equipment_type': self.excavator_type, 'show_for_mechanic': True},
        )
        operational, _ = DowntimeReason.objects.update_or_create(
            name='Заправка',
            defaults={'equipment_type': self.excavator_type, 'show_for_mechanic': False},
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=mechanical,
            started_at=self.event_at,
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=operational,
            started_at=self.event_at,
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            is_carryover=True,
            completed_at=None,
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.COMPLETED,
            is_carryover=True,
            completed_at=self.event_at,
        )
        request = RequestFactory().get(
            f'/reports/management/?date={self.selected_date:%Y-%m-%d}',
        )

        context = management_dashboard_context(request, self.access)

        self.assertEqual(context['active_trip_count'], 1)
        self.assertEqual(context['carryover_trip_count'], 1)
        self.assertEqual(context['daily_carryover_trip_count'], 1)
        self.assertEqual(context['open_mechanic_downtime_count'], 1)

    def test_unstaffed_load_stays_in_its_hour_after_delayed_sync_and_next_shift_unload(self):
        loaded = self.event_at + timedelta(hours=8, minutes=59)
        received = loaded + timedelta(minutes=5)
        trip = Trip.objects.create(
            truck=self.truck, excavator=self.excavator, rock_type=self.rock, dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD, loaded_at=loaded, volume_m3=Decimal('54'),
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=received)
        for done in (False, True):
            if done:
                Trip.objects.filter(pk=trip.pk).update(status=TripStatus.COMPLETED, completed_at=received)
            with self.subTest(done=done):
                day = build_hourly_grid(self.selected_date, 'day')
                self.assertEqual((day['trips'], day['volume'], day['running']), (1, 54, int(not done)))
                self.assertEqual([(h['label'], h['trips']) for h in day['hours'] if h['trips']], [('18', 1)])
                self.assertEqual(build_hourly_grid(self.selected_date, 'night')['trips'], 0)
                report = build_dispatcher_shift_report(self.selected_date, 'day')
                self.assertEqual(report['hourly']['hours'][-1]['volume'], 54)
                self.assertEqual(report['trips'], [])
                night = build_dispatcher_shift_report(self.selected_date, 'night')
                self.assertEqual(len(night['trips']), int(done))
                self.assertEqual(night['hourly_trips'], [])
                request = RequestFactory().get('/dispatcher/reports/', {
                    'date': self.selected_date.isoformat(), 'shift_type': 'day',
                })
                tile = dispatcher_reports_context(request, self.access)['report_tiles'][0]
                self.assertEqual(tile['primary'], '1 рейс.')
                self.assertEqual(tile['secondary'], '1 экск. / 54 м³')
                hourly_max = build_hourly_max(self.selected_date, 'day', '6', now=received)
                self.assertEqual(hourly_max['total']['actual'], '54')

    def test_dispatcher_grid_tile_counts_the_same_trips_as_each_open_grid(self):
        night = self.event_at + timedelta(hours=10)
        shift = EmployeeShift.objects.create(
            employee=self.employee, equipment=self.excavator, shift_type='night', opened_at=night,
        )

        def trip(status, at, volume, loading_shift=None):
            item = Trip.objects.create(
                truck=self.truck, excavator=self.excavator, rock_type=self.rock, dump_point=self.dump_point,
                status=status, volume_m3=Decimal(volume), loading_shift=loading_shift,
                completed_at=at if status == TripStatus.COMPLETED else None,
            )
            Trip.objects.filter(pk=item.pk).update(created_at=at)

        trip(TripStatus.COMPLETED, self.event_at, '50')
        trip(TripStatus.COMPLETED, night, '51')
        trip(TripStatus.UNCONTROLLED, night + timedelta(hours=1), '52', shift)
        trip(TripStatus.CANCELLED, night + timedelta(hours=2), '100', shift)
        trip(TripStatus.LOADED_WAITING_UNLOAD, night + timedelta(hours=6), '53.50', shift)
        trip(TripStatus.COMPLETED, self.event_at + timedelta(days=1), '100')
        totals = {}
        for kind in ('day', 'night'):
            grid = build_hourly_grid(self.selected_date, kind)
            totals[kind] = (grid['trips'], grid['volume'])
        self.assertEqual(totals, {'day': (1, Decimal('50')), 'night': (3, Decimal('156.50'))})

        for kind, count, value in (('day', 1, 50), ('night', 3, 157), ('', 4, 207)):
            with self.subTest(shift=kind):
                request = RequestFactory().get('/dispatcher/reports/', {
                    'date': self.selected_date.isoformat(), 'shift_type': kind,
                })
                context = dispatcher_reports_context(request, self.access)
                tile = context['report_tiles'][0]
                self.assertEqual(tile['primary'], f'{count} рейс.')
                self.assertEqual(tile['secondary'], f'1 экск. / {value} м³')
                self.assertEqual(context['kpis']['trips'], count)
                self.assertEqual(context['kpis']['volume'], str(value))

    def test_dispatcher_report_with_fact_and_no_plan_is_ready_not_critical(self):
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.COMPLETED,
            volume_m3=Decimal('198.00'),
            tonnage=Decimal('473.31'),
            completed_at=self.event_at,
        )
        request = RequestFactory().get(
            f'/dispatcher/reports/?date={self.selected_date:%Y-%m-%d}',
        )

        grid = dispatcher_reports_context(request, self.access)['report_tiles']
        self.assertEqual([tile['kind'] for tile in grid], ['shift-hourly-grid', 'shift-hourly-max', 'unloading-wait'])
        self.assertEqual(grid[2]['status_label'], 'Из приложения')
        self.assertEqual(grid[0]['status'], 'ok')
        self.assertEqual(grid[0]['primary'], '1 рейс.')

        self.access.role = Role.objects.create(code='manager', name='Руководитель')
        context = dispatcher_reports_context(request, self.access)
        self.assertEqual(len(context['report_tiles']), 10)
        self.assertIn(grid[0], context['report_tiles'])
        mining_tile = next(tile for tile in context['report_tiles'] if tile['kind'] == 'mining')
        customer_tile = next(tile for tile in context['report_tiles'] if tile['kind'] == 'customer')

        self.assertEqual(mining_tile['status'], 'ok')
        self.assertEqual(mining_tile['status_label'], 'готов')
        self.assertEqual(mining_tile['readiness'], 'План не задан')
        self.assertEqual(customer_tile['status'], 'ok')


class ShiftAnalyticsReportTests(TestCase):
    def setUp(self):
        self.admin_role = Role.objects.create(code='admin', name='Администратор')
        self.admin = Employee.objects.create(full_name='Администратор')
        self.admin_access = EmployeeAccess.objects.create(
            employee=self.admin,
            role=self.admin_role,
            access_code='100000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        session = self.client.session
        session['employee_access_id'] = self.admin_access.id
        session.save()

        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.truck_model = EquipmentModel.objects.create(
            equipment_type=self.truck_type,
            name='БелАЗ тест',
            body_volume_m3=Decimal('38.00'),
        )
        self.excavator_model = EquipmentModel.objects.create(
            equipment_type=self.excavator_type,
            name='ЭКГ тест',
        )
        self.truck = Equipment.objects.create(equipment_type=self.truck_type, model=self.truck_model, garage_number='25')
        self.open_truck = Equipment.objects.create(equipment_type=self.truck_type, model=self.truck_model, garage_number='26')
        self.excavator = Equipment.objects.create(equipment_type=self.excavator_type, model=self.excavator_model, garage_number='4')
        self.rock = RockType.objects.create(name='Скальная порода', density=Decimal('2.0000'), loosening_factor=Decimal('1.5000'))
        self.dump_point = DumpPoint.objects.create(name='ККД')
        TruckCapacityRule.objects.create(equipment_model=self.truck_model, rock_type=self.rock, volume_m3=Decimal('38.00'))

        self.driver = Employee.objects.create(full_name='Водитель')
        self.operator = Employee.objects.create(full_name='Машинист')
        self.date = timezone.localdate()
        opened_at = timezone.make_aware(
            datetime.combine(self.date, time(10, 0)),
            timezone.get_current_timezone(),
        )
        self.driver_shift = EmployeeShift.objects.create(
            employee=self.driver,
            shift_type='day',
            equipment=self.truck,
            opened_at=opened_at,
        )
        self.operator_shift = EmployeeShift.objects.create(
            employee=self.operator,
            shift_type='day',
            equipment=self.excavator,
            opened_at=opened_at,
        )
        self.completed_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            loading_shift=self.operator_shift,
            unloading_shift=self.driver_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3=Decimal('40.00'),
            tonnage=Decimal('80.00'),
            loading_horizon='75',
            loading_block='52',
            status=TripStatus.COMPLETED,
            completed_at=opened_at,
        )
        self.open_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.open_truck,
            excavator_operator=self.operator,
            loading_shift=self.operator_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            loading_horizon='75',
            loading_block='53',
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        Trip.objects.filter(pk__in=[self.completed_trip.pk, self.open_trip.pk]).update(created_at=opened_at)
        self.downtime_reason = DowntimeReason.objects.create(name='Тестовая зачистка забоя', show_for_excavator_operator=True)
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.downtime_reason,
            started_at=opened_at,
        )

    def test_assigned_early_handover_shifts_stay_in_selected_report_date(self):
        early_starts = (
            ('day', time(6, 40), 'Э-РАННЯЯ-1'),
            ('night', time(18, 40), 'Э-РАННЯЯ-2'),
        )
        expected_trip_ids = set()
        for shift_type, opened_time, garage_number in early_starts:
            opened_at = timezone.make_aware(
                datetime.combine(self.date, opened_time),
                timezone.get_current_timezone(),
            )
            equipment = Equipment.objects.create(
                equipment_type=self.excavator_type,
                model=self.excavator_model,
                garage_number=garage_number,
            )
            shift = EmployeeShift.objects.create(
                employee=Employee.objects.create(full_name=f'Машинист {garage_number}'),
                shift_type=shift_type,
                equipment=equipment,
                opened_at=opened_at,
                closed_at=opened_at + timedelta(hours=12),
            )
            trip = Trip.objects.create(
                excavator=equipment,
                truck=self.truck,
                loading_shift=shift,
                rock_type=self.rock,
                dump_point=self.dump_point,
                volume_m3=Decimal('38.00'),
                status=TripStatus.COMPLETED,
                completed_at=opened_at + timedelta(minutes=5),
            )
            expected_trip_ids.add(trip.id)

        analytics_trip_ids = {
            trip.id
            for trip in load_shift_analytics_data(self.date)['loading_trips']
        }
        request = RequestFactory().get('/reports/', {'date': self.date.isoformat()})
        mining_trip_ids = set(
            dispatcher_mining_trip_queryset(
                dispatcher_mining_filters(request)
            ).values_list('id', flat=True)
        )

        self.assertTrue(expected_trip_ids <= analytics_trip_ids)
        self.assertTrue(expected_trip_ids <= mining_trip_ids)

    def test_shift_analytics_counts_loading_unloading_and_downtimes(self):
        analytics = build_shift_analytics(self.date, 'day')

        self.assertEqual(analytics['totals']['loaded_trip_count'], 2)
        self.assertEqual(analytics['totals']['unloaded_trip_count'], 1)
        self.assertEqual(analytics['totals']['open_trip_count'], 1)
        self.assertEqual(analytics['totals']['volume_m3'], Decimal('78.00'))
        self.assertEqual(analytics['totals']['tonnage'], Decimal('156.00'))
        self.assertEqual(analytics['totals']['downtime_count'], 1)
        self.assertEqual(analytics['excavator_rows'][0]['loaded_count'], 2)
        self.assertEqual(analytics['truck_rows'][0]['unloaded_count'], 1)
        self.assertEqual(analytics['employee_rows'][0]['label'], 'Машинист')
        self.assertEqual(analytics['rock_rows'][0]['label'], 'Скальная порода')
        self.assertEqual(analytics['face_rows'][0]['label'], '75 / 52')

    def test_shift_analytics_uses_authoritative_shift_production_date(self):
        previous_opened_at = timezone.make_aware(
            datetime.combine(self.date - timedelta(days=1), time(20, 0)),
            timezone.get_current_timezone(),
        )
        long_operator_shift = EmployeeShift.objects.create(
            employee=self.operator,
            shift_type='day',
            equipment=self.excavator,
            opened_at=previous_opened_at,
            closed_at=timezone.now(),
        )
        long_driver_shift = EmployeeShift.objects.create(
            employee=self.driver,
            shift_type='day',
            equipment=self.truck,
            opened_at=previous_opened_at,
            closed_at=timezone.now(),
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            loading_shift=long_operator_shift,
            unloading_shift=long_driver_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            loading_horizon='76',
            loading_block='54',
            status=TripStatus.COMPLETED,
            completed_at=timezone.now(),
        )

        analytics = build_shift_analytics(self.date, 'day')

        self.assertEqual(analytics['totals']['loaded_trip_count'], 2)
        self.assertEqual(analytics['totals']['unloaded_trip_count'], 1)
        self.assertEqual(analytics['totals']['volume_m3'], Decimal('78.00'))

    def test_shift_analytics_report_page_renders_numbers(self):
        response = self.client.get(reverse('shift_analytics_report'), {'date': self.date.strftime('%Y-%m-%d'), 'shift_type': 'day'})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Сменная аналитика')
        self.assertContains(response, '78 м3')
        self.assertContains(response, 'Экскаваторы')
        self.assertContains(response, 'Самосвалы')
        self.assertContains(response, 'Сотрудники')
        self.assertContains(response, 'Тестовая зачистка забоя')
        self.assertContains(response, 'data-shift-analytics-refresh-root')
        self.assertContains(response, 'window.applyOperationalStateRefresh')
        self.assertContains(response, 'refreshShiftAnalyticsFromServer')

    def test_management_dynamics_counts_excavator_volume(self):
        dynamics = build_excavator_dynamics(self.date, self.date, 'day', [self.excavator.id])

        self.assertEqual(dynamics['total_volume'], Decimal('78.00'))
        self.assertEqual(dynamics['trip_count'], 2)
        self.assertEqual(dynamics['excavator_count'], 1)
        self.assertEqual(dynamics['bucket_rows'][0]['volume_display'], '78')
        self.assertIn('Экскаватор 4', dynamics['excavator_rows'][0]['label'])
        self.assertEqual(dynamics['best_excavator']['volume_display'], '78')
        self.assertTrue(dynamics['chart_series'])
        self.assertTrue(dynamics['analysis_signals'])

    def test_management_dynamics_applies_shift_filter_for_every_granularity(self):
        matrix_excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='МАТРИЦА-Э',
        )
        matrix_truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.truck_model,
            garage_number='МАТРИЦА-С',
        )
        day_at = timezone.make_aware(
            datetime.combine(self.date, time(10, 0)),
            timezone.get_current_timezone(),
        )
        night_at = timezone.make_aware(
            datetime.combine(self.date, time(20, 0)),
            timezone.get_current_timezone(),
        )
        day_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='Машинист матрицы день'),
            shift_type='day',
            equipment=matrix_excavator,
            opened_at=day_at,
            closed_at=night_at,
        )
        night_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='Машинист матрицы ночь'),
            shift_type='night',
            equipment=matrix_excavator,
            opened_at=night_at,
        )
        for marker, event_at, shift, volume in (
            ('day', day_at, day_shift, Decimal('11.00')),
            ('night', night_at, night_shift, Decimal('22.00')),
        ):
            trip = Trip.objects.create(
                excavator=matrix_excavator,
                truck=matrix_truck,
                loading_shift=shift,
                rock_type=self.rock,
                dump_point=self.dump_point,
                volume_m3=volume,
                status=TripStatus.COMPLETED,
                completed_at=event_at,
            )
            Trip.objects.filter(pk=trip.pk).update(created_at=event_at)

        for shift_type, expected_volume in (
            ('day', Decimal('11.00')),
            ('night', Decimal('22.00')),
        ):
            for granularity in ('hour', 'day', 'shift', 'month'):
                with self.subTest(shift_type=shift_type, granularity=granularity):
                    dynamics = build_excavator_dynamics(
                        self.date,
                        self.date,
                        granularity,
                        [matrix_excavator.id],
                        shift_type=shift_type,
                    )
                    self.assertEqual(dynamics['trip_count'], 1)
                    self.assertEqual(dynamics['total_volume'], expected_volume)
                    self.assertEqual(
                        sum(row['trip_count'] for row in dynamics['bucket_rows']),
                        1,
                    )
                    self.assertTrue(dynamics['chart_points'])
                    self.assertTrue(dynamics['chart_series'])

    def test_management_dynamics_keeps_authoritative_day_carryover_at_1900_boundary(self):
        matrix_excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='QA-P1-006-Э',
        )
        matrix_truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.truck_model,
            garage_number='QA-P1-006-С',
        )
        day_at = timezone.make_aware(
            datetime.combine(self.date, time(7, 0)),
            timezone.get_current_timezone(),
        )
        night_at = timezone.make_aware(
            datetime.combine(self.date, time(19, 0)),
            timezone.get_current_timezone(),
        )
        next_day_at = timezone.make_aware(
            datetime.combine(self.date + timedelta(days=1), time(7, 0)),
            timezone.get_current_timezone(),
        )
        day_loading_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='QA-P1-006 машинист день'),
            shift_type='day',
            equipment=matrix_excavator,
            opened_at=day_at,
            closed_at=night_at,
        )
        day_unloading_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='QA-P1-006 водитель день'),
            shift_type='day',
            equipment=matrix_truck,
            opened_at=day_at,
            closed_at=night_at,
        )
        night_unloading_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='QA-P1-006 водитель ночь'),
            shift_type='night',
            equipment=matrix_truck,
            opened_at=night_at,
            closed_at=next_day_at,
        )
        trip_rows = (
            (time(10, 0), day_unloading_shift),
            (time(18, 0), day_unloading_shift),
            (time(19, 2), night_unloading_shift),
        )
        for created_time, unloading_shift in trip_rows:
            created_at = timezone.make_aware(
                datetime.combine(self.date, created_time),
                timezone.get_current_timezone(),
            )
            trip = Trip.objects.create(
                excavator=matrix_excavator,
                truck=matrix_truck,
                loading_shift=day_loading_shift,
                unloading_shift=unloading_shift,
                rock_type=self.rock,
                dump_point=self.dump_point,
                volume_m3=Decimal('47.00'),
                status=TripStatus.COMPLETED,
                completed_at=created_at,
            )
            Trip.objects.filter(pk=trip.pk).update(created_at=created_at)

        legacy_at = timezone.make_aware(
            datetime.combine(self.date, time(19, 2)),
            timezone.get_current_timezone(),
        )
        legacy_trip = Trip.objects.create(
            excavator=matrix_excavator,
            truck=matrix_truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            volume_m3=Decimal('13.00'),
            status=TripStatus.COMPLETED,
            completed_at=legacy_at,
        )
        Trip.objects.filter(pk=legacy_trip.pk).update(created_at=legacy_at)

        for granularity in ('hour', 'day', 'shift', 'month'):
            with self.subTest(granularity=granularity):
                day_dynamics = build_excavator_dynamics(
                    self.date,
                    self.date,
                    granularity,
                    [matrix_excavator.id],
                    shift_type='day',
                )
                self.assertEqual(day_dynamics['trip_count'], 3)
                self.assertEqual(day_dynamics['total_volume'], Decimal('141.00'))
                night_dynamics = build_excavator_dynamics(
                    self.date,
                    self.date,
                    granularity,
                    [matrix_excavator.id],
                    shift_type='night',
                )
                self.assertEqual(night_dynamics['trip_count'], 1)
                self.assertEqual(night_dynamics['total_volume'], Decimal('13.00'))

        hourly_day = build_excavator_dynamics(
            self.date,
            self.date,
            'hour',
            [matrix_excavator.id],
            shift_type='day',
        )
        self.assertEqual(sum(row['trip_count'] for row in hourly_day['bucket_rows']), 3)
        self.assertEqual(sum(row['volume_m3'] for row in hourly_day['bucket_rows']), Decimal('141.00'))
        boundary_bucket = next(row for row in hourly_day['bucket_rows'] if row['label'].endswith('19:00'))
        self.assertEqual(boundary_bucket['trip_count'], 1)
        self.assertEqual(boundary_bucket['volume_m3'], Decimal('47.00'))
        self.assertEqual(hourly_day['chart_series'][0]['tooltip_points'][-1]['value'], '141')
        hourly_day_trips = build_excavator_dynamics(
            self.date,
            self.date,
            'hour',
            [matrix_excavator.id],
            shift_type='day',
            chart_mode='trips',
        )
        self.assertEqual(hourly_day_trips['chart_series'][0]['tooltip_points'][-1]['value'], '3')

        hourly_night = build_excavator_dynamics(
            self.date,
            self.date,
            'hour',
            [matrix_excavator.id],
            shift_type='night',
        )
        self.assertEqual(hourly_night['trip_count'], 1)
        self.assertEqual(hourly_night['total_volume'], Decimal('13.00'))

    def test_management_dynamics_keeps_authoritative_night_carryover_at_0700_boundary(self):
        matrix_excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='QA-P1-006-НОЧЬ-Э',
        )
        matrix_truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.truck_model,
            garage_number='QA-P1-006-НОЧЬ-С',
        )
        night_at = timezone.make_aware(
            datetime.combine(self.date, time(19, 0)),
            timezone.get_current_timezone(),
        )
        next_day_boundary = timezone.make_aware(
            datetime.combine(self.date + timedelta(days=1), time(7, 0)),
            timezone.get_current_timezone(),
        )
        night_loading_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='QA-P1-006 машинист ночь'),
            shift_type='night',
            equipment=matrix_excavator,
            opened_at=night_at,
            closed_at=next_day_boundary,
        )
        normal_at = timezone.make_aware(
            datetime.combine(self.date, time(20, 0)),
            timezone.get_current_timezone(),
        )
        normal_trip = Trip.objects.create(
            excavator=matrix_excavator,
            truck=matrix_truck,
            loading_shift=night_loading_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            volume_m3=Decimal('47.00'),
            status=TripStatus.COMPLETED,
            completed_at=normal_at,
        )
        Trip.objects.filter(pk=normal_trip.pk).update(created_at=normal_at)
        carryover_at = next_day_boundary + timedelta(minutes=2)
        trip = Trip.objects.create(
            excavator=matrix_excavator,
            truck=matrix_truck,
            loading_shift=night_loading_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            volume_m3=Decimal('47.00'),
            status=TripStatus.COMPLETED,
            completed_at=carryover_at,
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=carryover_at)

        for granularity in ('hour', 'day', 'shift', 'month'):
            with self.subTest(granularity=granularity):
                dynamics = build_excavator_dynamics(
                    self.date,
                    self.date,
                    granularity,
                    [matrix_excavator.id],
                    shift_type='night',
                )
                self.assertEqual(dynamics['trip_count'], 2)
                self.assertEqual(dynamics['total_volume'], Decimal('94.00'))
                self.assertEqual(sum(row['trip_count'] for row in dynamics['bucket_rows']), 2)
                self.assertEqual(
                    sum(row['volume_m3'] for row in dynamics['bucket_rows']),
                    Decimal('94.00'),
                )
                self.assertEqual(dynamics['chart_series'][0]['tooltip_points'][-1]['value'], '94')
                trips_dynamics = build_excavator_dynamics(
                    self.date,
                    self.date,
                    granularity,
                    [matrix_excavator.id],
                    shift_type='night',
                    chart_mode='trips',
                )
                self.assertEqual(trips_dynamics['chart_series'][0]['tooltip_points'][-1]['value'], '2')
                day_dynamics = build_excavator_dynamics(
                    self.date,
                    self.date,
                    granularity,
                    [matrix_excavator.id],
                    shift_type='day',
                )
                self.assertEqual(day_dynamics['trip_count'], 0)

        hourly_dynamics = build_excavator_dynamics(
            self.date,
            self.date,
            'hour',
            [matrix_excavator.id],
            shift_type='night',
        )
        boundary_bucket = next(row for row in hourly_dynamics['bucket_rows'] if row['label'].endswith('07:00'))
        self.assertEqual(boundary_bucket['trip_count'], 1)
        self.assertEqual(boundary_bucket['volume_m3'], Decimal('47.00'))

    def test_management_dynamics_hour_range_keeps_start_and_end_dates(self):
        previous_date = self.date - timedelta(days=1)
        previous_created_at = timezone.make_aware(
            datetime.combine(previous_date, time(16, 0)),
            timezone.get_current_timezone(),
        )
        previous_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            loading_shift=self.operator_shift,
            unloading_shift=self.driver_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3=Decimal('12.00'),
            tonnage=Decimal('24.00'),
            status=TripStatus.COMPLETED,
            completed_at=previous_created_at,
        )
        Trip.objects.filter(pk=previous_trip.pk).update(created_at=previous_created_at)

        dynamics = build_excavator_dynamics(previous_date, self.date, 'hour', [self.excavator.id], shift_type='day')

        self.assertEqual(dynamics['date_from'], previous_date)
        self.assertEqual(dynamics['date_to'], self.date)
        self.assertEqual(len(dynamics['bucket_rows']), 26)
        self.assertEqual(dynamics['total_volume'], Decimal('90.00'))
        self.assertEqual(dynamics['bucket_rows'][0]['label'], f'{previous_date:%d.%m} 07:00')
        self.assertEqual(dynamics['bucket_rows'][-1]['label'], f'{self.date:%d.%m} 19:00')

    def test_management_dynamics_chart_modes_use_loaded_events(self):
        event_at = timezone.make_aware(
            datetime.combine(self.date, time(11, 15)),
            timezone.get_current_timezone(),
        )
        action = TripClientAction.objects.create(
            action_type='truck_loaded',
            client_action_id='dyn-loaded-1',
            trip=self.completed_trip,
            actor=self.operator,
        )
        TripClientAction.objects.filter(pk=action.pk).update(created_at=event_at)

        dynamics = build_excavator_dynamics(
            self.date,
            self.date,
            'hour',
            [self.excavator.id],
            shift_type='day',
            chart_mode='trips',
        )

        self.assertEqual(dynamics['chart_mode'], 'trips')
        self.assertEqual(dynamics['chart_y_axis_title'], 'рейсы')
        self.assertTrue(dynamics['chart_series'])
        self.assertTrue(dynamics['chart_series'][0]['area_path'])
        self.assertIn('11:00', [tick['label'] for tick in dynamics['chart_x_axis_ticks']])

    def test_management_dynamics_loaded_event_does_not_move_report_bucket(self):
        created_at = timezone.make_aware(
            datetime.combine(self.date, time(10, 45)),
            timezone.get_current_timezone(),
        )
        loaded_at = timezone.make_aware(
            datetime.combine(self.date, time(11, 15)),
            timezone.get_current_timezone(),
        )
        other_excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='9',
        )
        other_operator_shift = EmployeeShift.objects.create(
            employee=self.operator,
            shift_type='day',
            equipment=other_excavator,
            opened_at=created_at,
            closed_at=loaded_at,
        )
        trip = Trip.objects.create(
            excavator=other_excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            loading_shift=other_operator_shift,
            unloading_shift=self.driver_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3=Decimal('40.00'),
            tonnage=Decimal('80.00'),
            status=TripStatus.COMPLETED,
            completed_at=loaded_at,
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=created_at)
        action = TripClientAction.objects.create(
            action_type='truck_loaded',
            client_action_id='dyn-loaded-bucket-check',
            trip=trip,
            actor=self.operator,
        )
        TripClientAction.objects.filter(pk=action.pk).update(created_at=loaded_at)

        dynamics = build_excavator_dynamics(
            self.date,
            self.date,
            'hour',
            [other_excavator.id],
            shift_type='day',
            chart_mode='trips',
        )

        rows_by_label = {row['label'][-5:]: row for row in dynamics['bucket_rows']}
        self.assertEqual(rows_by_label['10:00']['volume_m3'], Decimal('40.00'))
        self.assertEqual(rows_by_label['11:00']['volume_m3'], Decimal('0'))
        self.assertTrue(dynamics['chart_series'])

    def test_management_dynamics_page_renders_graph(self):
        response = self.client.get(
            reverse('management_dynamics'),
            {
                'date_from': self.date.strftime('%Y-%m-%d'),
                'date_to': self.date.strftime('%Y-%m-%d'),
                'granularity': 'day',
                'excavators': [str(self.excavator.id)],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Динамика экскаваторов')
        self.assertContains(response, '78 м3')
        self.assertContains(response, 'management-dynamics-excavator-chip')
        self.assertContains(response, 'data-management-dynamics-all')
        self.assertContains(response, 'data-management-dynamics-selector-toggle')
        self.assertContains(response, 'management-dynamics-selector-popover')
        self.assertContains(response, 'management-dynamics-table')
        self.assertContains(response, 'management-dynamics-signals')
        self.assertContains(response, 'name="excavators"')
        self.assertNotContains(response, 'select name="excavators" multiple')
        self.assertContains(response, 'name="chart_mode"')
        self.assertContains(response, 'data-management-dynamics-chart-mode')
        self.assertContains(response, 'management-dynamics-chart-mode')
        self.assertContains(response, 'data-management-dynamics-refresh-root')
        self.assertContains(response, 'refreshManagementDynamicsFromServer')
        self.assertContains(response, 'window.applyOperationalStateRefresh')

    def test_management_dashboard_context_includes_shift_analytics_flow(self):
        request = RequestFactory().get('/reports/management/', {'date': self.date.strftime('%Y-%m-%d')})

        context = management_dashboard_context(request, self.admin_access)

        self.assertEqual(context['shift_analytics_totals']['loaded_trip_count'], 2)
        self.assertEqual(context['shift_analytics_totals']['unloaded_trip_count'], 1)
        self.assertEqual(context['shift_analytics_totals']['open_trip_count'], 1)
        self.assertEqual(context['shift_analytics_totals']['volume_m3'], Decimal('78.00'))
        self.assertEqual(context['shift_analytics_shift_cards'][0]['totals']['loaded_trip_count'], 2)

    def test_overview_counts_uncontrolled_loads_from_the_selected_day(self):
        for shift in (self.operator_shift, None):
            trip = Trip.objects.create(
                loading_shift=shift, excavator=self.excavator, truck=self.truck,
                rock_type=self.rock, dump_point=self.dump_point, status=TripStatus.UNCONTROLLED,
            )
            Trip.objects.filter(pk=trip.pk).update(created_at=self.operator_shift.opened_at - timedelta(days=2))

        response = self.client.get(reverse('management_dashboard'), {'date': self.date.isoformat()})
        outcomes = dict(response.context['overview_loading_outcomes'])
        self.assertEqual(outcomes, {'Завершены': 1, 'Ожидают разгрузки': 1, 'Без контроля разгрузки': 1})
        self.assertEqual(sum(outcomes.values()), response.context['shift_analytics_totals']['loaded_trip_count'])

    def test_management_dashboard_reuses_source_and_preserves_day_night_totals(self):
        night_at = timezone.make_aware(
            datetime.combine(self.date, time(20, 0)),
            timezone.get_current_timezone(),
        )
        EmployeeShift.objects.filter(
            pk__in=[self.driver_shift.pk, self.operator_shift.pk],
        ).update(closed_at=night_at)
        night_driver_shift = EmployeeShift.objects.create(
            employee=self.driver,
            shift_type='night',
            equipment=self.truck,
            opened_at=night_at,
        )
        night_operator_shift = EmployeeShift.objects.create(
            employee=self.operator,
            shift_type='night',
            equipment=self.excavator,
            opened_at=night_at,
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            loading_shift=night_operator_shift,
            unloading_shift=night_driver_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3=Decimal('50.00'),
            tonnage=Decimal('100.00'),
            status=TripStatus.COMPLETED,
            completed_at=night_at,
        )

        source = load_shift_analytics_data(self.date)
        standalone_day = build_shift_analytics(self.date, 'day')
        standalone_night = build_shift_analytics(self.date, 'night')
        shared_day = build_shift_analytics(
            self.date,
            'day',
            source=source,
            totals_only=True,
        )
        shared_night = build_shift_analytics(
            self.date,
            'night',
            source=source,
            totals_only=True,
        )
        request = RequestFactory().get(
            '/reports/management/',
            {'date': self.date.strftime('%Y-%m-%d')},
        )
        context = management_dashboard_context(request, self.admin_access)

        self.assertEqual(shared_day['totals'], standalone_day['totals'])
        self.assertEqual(shared_night['totals'], standalone_night['totals'])
        self.assertEqual(shared_day['excavator_rows'], [])
        self.assertEqual(shared_night['truck_rows'], [])
        self.assertEqual(
            context['shift_analytics_shift_cards'][0]['totals'],
            standalone_day['totals'],
        )
        self.assertEqual(
            context['shift_analytics_shift_cards'][1]['totals'],
            standalone_night['totals'],
        )
        self.assertEqual(context['shift_analytics_totals']['volume_m3'], Decimal('128.00'))
        self.assertEqual(context['daily_total_volume'], Decimal('90.00'))
        self.assertEqual(context['trend_total_volume'], Decimal('90.00'))

    def test_management_dashboard_query_count_is_bounded_when_trip_count_grows(self):
        url = reverse('management_dashboard')
        params = {'date': self.date.strftime('%Y-%m-%d')}

        with CaptureQueriesContext(connection) as baseline_queries:
            baseline_response = self.client.get(url, params)
        self.assertEqual(baseline_response.status_code, 200)

        for index in range(40):
            Trip.objects.create(
                excavator=self.excavator,
                truck=self.truck,
                excavator_operator=self.operator,
                driver=self.driver,
                loading_shift=self.operator_shift,
                unloading_shift=self.driver_shift,
                rock_type=self.rock,
                dump_point=self.dump_point,
                actual_dump_point=self.dump_point,
                volume_m3=Decimal('40.00'),
                tonnage=Decimal('80.00'),
                status=TripStatus.COMPLETED,
                completed_at=self.completed_trip.completed_at + timedelta(minutes=index + 1),
            )

        with CaptureQueriesContext(connection) as expanded_queries:
            expanded_response = self.client.get(url, params)
        self.assertEqual(expanded_response.status_code, 200)
        self.assertEqual(len(expanded_queries), len(baseline_queries))
        self.assertLessEqual(len(expanded_queries), 32)

    def test_management_dashboard_export_keeps_page_totals(self):
        params = {'date': self.date.strftime('%Y-%m-%d')}
        context = management_dashboard_context(
            RequestFactory().get('/reports/management/', params),
            self.admin_access,
        )

        response = self.client.get(reverse('management_dashboard_export'), params)

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        summary = {
            row[0].value: row[1].value
            for row in workbook['Сводка'].iter_rows(min_row=6, max_col=2)
            if row[0].value
        }
        self.assertEqual(summary['Факт за сутки, м3'], context['daily_total_volume'])
        self.assertEqual(summary['Рейсы за сутки'], context['daily_trip_count'])
        self.assertEqual(summary['Факт за 7 дней, м3'], context['trend_total_volume'])
        self.assertEqual(summary['Рейсы за 7 дней'], context['trend_trip_count'])

    def test_management_dashboard_page_renders_shift_analytics_flow(self):
        response = self.client.get(reverse('management_dashboard'), {'date': self.date.strftime('%Y-%m-%d')})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Погрузка')
        self.assertContains(response, 'Завершённые рейсы')
        self.assertContains(response, 'Работа по сменам')
        self.assertContains(response, 'Завершённые рейсы за выбранные сутки')
        self.assertEqual(len(response.context['overview_completed_rows']), 1)
        self.assertEqual(response.context['overview_completed_rows'][0]['volume_m3'], Decimal('40.00'))

    def test_management_overview_sources_reconcile_to_totals_and_link_to_history_for_manager(self):
        url = reverse('management_dashboard')
        params = {'date': self.date.isoformat()}
        response = self.client.get(url, params)
        loaded, completed = response.context['overview_sources']
        self.assertEqual([(item['number'], item['count'], item['volume']) for item in loaded['rows']],
                         [('4', 2, Decimal('78.00'))])
        self.assertEqual([(item['number'], item['count'], item['volume']) for item in completed['rows']],
                         [('25', 1, Decimal('40.00'))])
        self.assertNotContains(response, 'data-overview-machine')
        self.assertNotContains(response, 'id="overview-hour-data"')

        manager = Role.objects.create(code='manager', name='Руководство')
        employee = Employee.objects.create(full_name='Руководитель', status=Employee.Status.ACTIVE)
        access = EmployeeAccess.objects.create(
            employee=employee, role=manager, status=EmployeeAccess.Status.ACTIVATED, access_code='700001',
        )
        session = self.client.session
        session['employee_access_id'] = access.id
        session.save()
        response = self.client.get(url, params)
        hours = response.context['overview_hours']['equipment']
        refreshed = self.client.get(url, {**params, '_operational_fragment': 'management-overview'})
        refreshed_html = refreshed.json()['html']
        self.assertIn('<div hidden id="overview-hour-data">', refreshed_html)
        self.assertNotContains(response, 'id="overview-machine-hours"')
        for source, equipment in zip(response.context['overview_sources'], (self.excavator, self.truck)):
            row = source['rows'][0]
            self.assertIn(escape(f'"{row["hours_key"]}":'), refreshed_html)
            self.assertContains(response, f'data-overview-hours="{row["hours_key"]}"')
            self.assertEqual(hours[row['hours_key']]['unknown'], {
                'count': row['count'], 'volume': row['volume'], 'missing': 0,
            })
            card = reverse('management_shift_history_detail', args=[equipment.pk])
            self.assertEqual(row['card_url'], f'{card}?date={self.date}&shift_type=day#history-card')
            tile = f'<a class="overview-tile-hit" href="{escape(row["card_url"])}"'
            self.assertContains(response, tile)
            self.assertIn(tile, refreshed_html)
            fragment = self.client.get(card, {**params, 'shift_type': 'day', '_fragment': 'card'})
            self.assertContains(fragment, f'data-equipment-id="{equipment.pk}"')

    def test_management_date_defaults_to_workday_and_prefers_explicit_filter(self):
        workday = self.date + timedelta(days=14)
        for route in ('management_dashboard', 'customer_daily_report'):
            with self.subTest(route=route), patch('reports.views.production_work_date', return_value=workday):
                response = self.client.get(reverse(route))
                self.assertEqual(response.context['selected_date'], workday)
                response = self.client.get(reverse(route), {
                    'date': self.date.isoformat(), 'overview_date': workday.isoformat(),
                })
                self.assertEqual(response.context['selected_date'], self.date)
                self.assertContains(response, f'data-management-overview-date>{self.date:%d.%m.%Y}</strong>')

    def test_management_dashboard_refresh_serves_only_the_versioned_overview(self):
        state = bump_operational_state('overview refresh test')
        response = self.client.get(reverse('management_dashboard'), {
            'date': self.date.isoformat(),
            '_operational_fragment': 'management-overview',
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        fragment = response.json()
        self.assertEqual(fragment['contract'], 'operational-fragment-v1')
        self.assertEqual(fragment['screen'], 'management-overview')
        self.assertEqual(fragment['version'], state.version)
        self.assertIn('data-management-overview-live', fragment['html'])
        self.assertIn('Работа по сменам', fragment['html'])
        self.assertNotIn('data-management-workplace-header', fragment['html'])
        self.assertNotIn('management-dashboard-filters', fragment['html'])

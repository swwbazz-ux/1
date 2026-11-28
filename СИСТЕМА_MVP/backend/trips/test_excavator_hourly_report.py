from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, EquipmentModel, EquipmentType, RockType
from shifts.models import EmployeeShift
from users.models import Employee, EmployeeAccess, Role

from .excavator_hourly_report import build_excavator_hourly_report
from .models import Trip, TripClientAction, TripStatus
from users.role_apps import ROLE_APPS_BY_CODE


class ExcavatorHourlyReportTests(TestCase):
    def setUp(self):
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator_model = EquipmentModel.objects.create(
            equipment_type=self.excavator_type,
            name='ЭКГ тест',
        )
        self.belaz_model = EquipmentModel.objects.create(
            equipment_type=self.truck_type,
            name='БелАЗ 7513',
        )
        self.nhl_model = EquipmentModel.objects.create(
            equipment_type=self.truck_type,
            name='NHL NTE240',
        )
        self.excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='ЭКС-99',
        )
        self.other_excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='ЭКС-100',
        )
        self.belaz = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.belaz_model,
            garage_number='ТЕСТ-1',
        )
        self.nhl = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.nhl_model,
            garage_number='N-1',
        )
        self.unknown = Equipment.objects.create(
            equipment_type=self.truck_type,
            garage_number='U-1',
        )
        self.point_a = DumpPoint.objects.create(name='Склад 2.1')
        self.point_b = DumpPoint.objects.create(name='ККД')
        self.actual_point = DumpPoint.objects.create(name='СКДР')
        self.rock = RockType.objects.create(name='Руда тест', density='2.5', loosening_factor='1.4')
        self.role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        self.operator = Employee.objects.create(full_name='Иванов И.И.', status=Employee.Status.ACTIVE)
        self.access = EmployeeAccess.objects.create(
            employee=self.operator,
            role=self.role,
            access_code='778899',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )

    def trip(self, truck, loaded_at, *, excavator=None, status=TripStatus.COMPLETED,
             dump_point=None, assigned_dump_point=None, actual_dump_point=None,
             loading_shift=None, passive=False, legacy_without_assignment=False):
        dump_point = dump_point or self.point_a
        return Trip.objects.create(
            excavator=excavator or self.excavator,
            truck=truck,
            excavator_operator=self.operator,
            loading_shift=loading_shift,
            rock_type=self.rock,
            dump_point=dump_point,
            assigned_dump_point=(
                None if legacy_without_assignment
                else (assigned_dump_point or dump_point)
            ),
            actual_dump_point=actual_dump_point,
            status=status,
            loaded_at=loaded_at,
            driver_participation_recorded=passive,
            driver_control_shift=None if passive else loading_shift,
        )

    def test_builds_two_hour_blocks_from_equipment_models_without_plan_group_membership(self):
        captured_at = timezone.make_aware(datetime(2026, 9, 14, 11, 24))
        old_shift = EmployeeShift.objects.create(
            employee=self.operator,
            equipment=self.excavator,
            shift_type='day',
            opened_at=captured_at - timedelta(hours=4),
            closed_at=captured_at - timedelta(minutes=50),
        )
        self.trip(self.belaz, captured_at - timedelta(minutes=75), loading_shift=old_shift)
        self.trip(
            self.nhl,
            captured_at - timedelta(minutes=15),
            assigned_dump_point=self.point_b,
            actual_dump_point=self.actual_point,
        )
        self.trip(self.belaz, captured_at - timedelta(minutes=5), passive=True)
        self.trip(self.unknown, captured_at - timedelta(minutes=2), dump_point=self.point_b)
        self.trip(
            self.belaz,
            captured_at - timedelta(minutes=1),
            actual_dump_point=self.actual_point,
            legacy_without_assignment=True,
        )
        self.trip(self.belaz, captured_at - timedelta(minutes=3), status=TripStatus.CANCELLED)
        self.trip(self.belaz, captured_at - timedelta(minutes=4), excavator=self.other_excavator)

        with self.assertNumQueries(2):
            report = build_excavator_hourly_report(self.excavator, captured_at=captured_at)

        self.assertEqual(report['schema_version'], 2)
        self.assertEqual([hour['code'] for hour in report['hours']], ['current', 'previous'])
        current, previous = report['hours']
        current_by_point = {row['dump_point']: row for row in current['rows']}
        self.assertEqual(current_by_point['Склад 2.1'], {
            'dump_point_id': self.point_a.pk,
            'dump_point': 'Склад 2.1',
            'belaz': 1,
            'nhl': 0,
        })
        self.assertEqual(current_by_point['ККД']['nhl'], 1)
        self.assertEqual(current_by_point['Точка не определена']['belaz'], 1)
        self.assertNotIn('СКДР', current_by_point)
        self.assertEqual(current['totals'], {'belaz': 2, 'nhl': 1, 'trip_count': 3})
        self.assertEqual(current['source_trip_count'], 4)
        self.assertEqual(current['unclassified_trip_count'], 1)
        self.assertEqual(previous['totals'], {'belaz': 1, 'nhl': 0, 'trip_count': 1})
        self.assertEqual(report['data_quality']['unknown_dump_point_trip_count'], 1)
        self.assertFalse(report['data_quality']['complete'])

    def test_downtimes_are_split_at_hour_boundary_and_grouped_by_reason(self):
        captured_at = timezone.make_aware(datetime(2026, 9, 14, 11, 24))
        waiting, _ = DowntimeReason.objects.update_or_create(
            name='Ожидание самосвалов',
            defaults={'show_for_excavator_operator': True, 'sort_order': 10},
        )
        technical, _ = DowntimeReason.objects.update_or_create(
            name='Технический простой',
            defaults={'show_for_excavator_operator': True, 'sort_order': 20},
        )
        shift_change, _ = DowntimeReason.objects.update_or_create(
            name='Пересменка',
            defaults={'show_for_excavator_operator': True, 'sort_order': 30},
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=waiting,
            started_at=timezone.make_aware(datetime(2026, 9, 14, 10, 50)),
            ended_at=timezone.make_aware(datetime(2026, 9, 14, 11, 18)),
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=technical,
            started_at=timezone.make_aware(datetime(2026, 9, 14, 9, 55)),
            ended_at=timezone.make_aware(datetime(2026, 9, 14, 10, 8)),
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            reason=shift_change,
            started_at=timezone.make_aware(datetime(2026, 9, 14, 11, 18)),
        )
        DowntimeEvent.objects.create(
            equipment=self.other_excavator,
            reason=waiting,
            started_at=timezone.make_aware(datetime(2026, 9, 14, 11, 0)),
        )

        report = build_excavator_hourly_report(self.excavator, captured_at=captured_at)

        current, previous = report['hours']
        self.assertEqual(current['downtimes']['total_seconds'], 24 * 60)
        self.assertEqual(current['downtimes']['total_label'], '24 мин')
        self.assertEqual(
            [(row['reason'], row['duration_seconds']) for row in current['downtimes']['rows']],
            [('Ожидание самосвалов', 18 * 60), ('Пересменка', 6 * 60)],
        )
        self.assertEqual(previous['downtimes']['total_seconds'], 18 * 60)
        self.assertEqual(
            [(row['reason'], row['duration_seconds']) for row in previous['downtimes']['rows']],
            [('Ожидание самосвалов', 10 * 60), ('Технический простой', 8 * 60)],
        )

    def test_empty_hours_include_explicit_empty_downtime_summary(self):
        captured_at = timezone.make_aware(datetime(2026, 9, 14, 11, 24))

        report = build_excavator_hourly_report(self.excavator, captured_at=captured_at)

        self.assertTrue(all(hour['downtimes']['is_empty'] for hour in report['hours']))
        self.assertEqual([hour['downtimes']['total_label'] for hour in report['hours']], ['0 мин', '0 мин'])

    def test_empty_report_keeps_grand_total_and_omits_empty_groups(self):
        captured_at = timezone.make_aware(datetime(2026, 9, 14, 11, 24))
        report = build_excavator_hourly_report(self.excavator, captured_at=captured_at)

        self.assertEqual([hour['rows'] for hour in report['hours']], [[], []])
        self.assertEqual([hour['totals']['trip_count'] for hour in report['hours']], [0, 0])
        self.assertTrue(all(hour['is_empty'] for hour in report['hours']))

    def test_midnight_period_labels_include_both_dates(self):
        captured_at = timezone.make_aware(datetime(2026, 9, 14, 0, 17))
        report = build_excavator_hourly_report(self.excavator, captured_at=captured_at)

        current, previous = report['hours']
        self.assertEqual(previous['period']['label'], '13.09 23:00–14.09 00:00')
        self.assertEqual(current['period']['label'], '00:00–00:17')

    def test_hour_boundaries_are_half_open_and_never_double_counted(self):
        captured_at = timezone.make_aware(datetime(2026, 9, 14, 11, 24))
        self.trip(self.belaz, timezone.make_aware(datetime(2026, 9, 14, 10, 59, 59, 999999)))
        self.trip(self.belaz, timezone.make_aware(datetime(2026, 9, 14, 11, 0)))
        self.trip(self.belaz, captured_at)

        report = build_excavator_hourly_report(self.excavator, captured_at=captured_at)

        current, previous = report['hours']
        self.assertEqual(current['totals']['trip_count'], 1)
        self.assertEqual(previous['totals']['trip_count'], 1)

    def load_mark(self, trip, occurred_at, sequence):
        event = OfflineFieldEvent.objects.create(
            event_id=f'test-mark-{sequence}', event_type='excavator.trip.loaded',
            actor=self.operator, access=self.access, role_code=self.role.code,
            device_id='test-excavator', sequence=sequence, occurred_at=occurred_at,
            trip=trip, status=OfflineFieldEventStatus.ACCEPTED,
        )
        TripClientAction.objects.create(
            trip=trip, actor=self.operator, action_type='truck_loaded',
            client_action_id=event.event_id,
        )

    def test_rapid_replacement_counts_once_in_the_hour_of_the_first_mark(self):
        first_at = timezone.make_aware(datetime(2026, 11, 28, 9, 59, 55))
        second_at = first_at + timedelta(seconds=17)
        shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type='day',
            opened_at=first_at - timedelta(hours=1),
        )
        first, second = [
            self.trip(self.belaz, at, status=TripStatus.UNCONTROLLED,
                      dump_point=self.point_b, loading_shift=shift, passive=True)
            for at in (first_at, second_at)
        ]
        Trip.objects.filter(pk__in=[first.pk, second.pk]).update(volume_m3='51.00')
        Trip.objects.filter(pk=first.pk).update(superseded_by=second, operationally_closed_at=second_at)
        self.load_mark(first, first_at, 1)
        self.load_mark(second, second_at - timedelta(seconds=1), 2)
        # A late receipt associated with the second trip cannot stand in for its originating event.
        OfflineFieldEvent.objects.create(
            event_id='late-receipt', event_type='excavator.trip.loaded',
            actor=self.operator, access=self.access, role_code=self.role.code,
            device_id='test-excavator', sequence=3, occurred_at=first_at - timedelta(minutes=4),
            trip=second, status=OfflineFieldEventStatus.ACCEPTED,
        )
        self.trip(self.nhl, second_at + timedelta(minutes=4), dump_point=self.point_b)

        with self.assertNumQueries(2):
            report = build_excavator_hourly_report(self.excavator, captured_at=second_at + timedelta(minutes=15))
        latest, previous = report['hours']
        self.assertEqual(latest['totals'], {'belaz': 0, 'nhl': 1, 'trip_count': 1})
        self.assertEqual(previous['totals'], {'belaz': 1, 'nhl': 0, 'trip_count': 1})
        self.assertEqual(Trip.objects.count(), 3)

    def test_distinct_passive_loads_in_one_delivery_batch_both_count(self):
        first_at = timezone.make_aware(datetime(2026, 11, 28, 10, 20, 4))
        second_at = first_at + timedelta(seconds=17)
        shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type='day',
            opened_at=first_at - timedelta(hours=1),
        )
        first, second = [
            self.trip(self.belaz, at, status=TripStatus.UNCONTROLLED,
                      dump_point=self.point_b, loading_shift=shift, passive=True)
            for at in (first_at, second_at)
        ]
        Trip.objects.filter(pk__in=[first.pk, second.pk]).update(volume_m3='51.00')
        Trip.objects.filter(pk=first.pk).update(superseded_by=second, operationally_closed_at=second_at)
        self.load_mark(first, first_at - timedelta(minutes=8), 1)
        self.load_mark(second, second_at - timedelta(seconds=1), 2)

        report = build_excavator_hourly_report(self.excavator, captured_at=second_at + timedelta(minutes=15))
        self.assertEqual(report['hours'][0]['totals']['belaz'], 2)

        OfflineFieldEvent.objects.filter(trip=first).update(occurred_at=first_at)
        with self.subTest('explicitly confirmed new cycle'):
            OfflineFieldEvent.objects.filter(trip=second).update(payload={'load_intent': 'new_cycle'})
            report = build_excavator_hourly_report(self.excavator, captured_at=second_at + timedelta(minutes=15))
            self.assertEqual(report['hours'][0]['totals']['belaz'], 2)
            OfflineFieldEvent.objects.filter(trip=second).update(payload={})
        with self.subTest('different assigned destination'):
            Trip.objects.filter(pk=second.pk).update(assigned_dump_point=self.point_a)
            report = build_excavator_hourly_report(self.excavator, captured_at=second_at + timedelta(minutes=15))
            self.assertEqual(report['hours'][0]['totals']['belaz'], 2)
            Trip.objects.filter(pk=second.pk).update(assigned_dump_point=self.point_b)
        with self.subTest('known unload on the first trip'):
            Trip.objects.filter(pk=first.pk).update(unload_received_at=second_at - timedelta(seconds=1))
            report = build_excavator_hourly_report(self.excavator, captured_at=second_at + timedelta(minutes=15))
            self.assertEqual(report['hours'][0]['totals']['belaz'], 2)

    def test_endpoint_uses_only_excavator_from_open_shift(self):
        captured_at = timezone.make_aware(datetime(2026, 9, 14, 11, 24))
        EmployeeShift.objects.create(
            employee=self.operator,
            equipment=self.excavator,
            workplace_code='excavator_operator',
            shift_type='day',
            opened_at=captured_at - timedelta(hours=2),
        )
        self.trip(self.belaz, captured_at - timedelta(minutes=10))
        self.trip(
            self.nhl,
            captured_at - timedelta(minutes=9),
            excavator=self.other_excavator,
        )
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()

        with patch(
            'trips.excavator_hourly_report.timezone.now',
            return_value=captured_at,
        ):
            response = self.client.get(reverse('excavator_hourly_report'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response.json()['excavator']['id'], self.excavator.pk)
        self.assertEqual(response.json()['hours'][0]['totals']['trip_count'], 1)
        self.assertEqual(response.json()['hours'][1]['totals']['trip_count'], 0)
        self.assertEqual(
            sum(hour['totals']['trip_count'] for hour in response.json()['hours']),
            1,
        )

    def test_endpoint_requires_open_shift_and_work_screen_exposes_entry(self):
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()
        report_response = self.client.get(reverse('excavator_hourly_report'))
        self.assertEqual(report_response.status_code, 409)
        self.assertEqual(report_response.json()['code'], 'open_shift_required')

        work_response = self.client.get(reverse('excavator_work'))
        self.assertContains(work_response, 'data-eo-hourly-report-open')
        self.assertContains(work_response, reverse('excavator_hourly_report'))
        self.assertContains(
            work_response,
            ROLE_APPS_BY_CODE['excavator_operator'].shell_version,
        )

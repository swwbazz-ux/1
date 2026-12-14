from datetime import date
from decimal import Decimal

from django.test import TestCase

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from shifts.models import EmployeeShift, ShiftType
from trips.models import Trip, TripClientAction, TripStatus
from users.models import Employee, EmployeeAccess, Role

from .management_shift_history import build_live_fleet, build_shift_history
from .management_overview_hours import equipment_hour_breakdown
from .test_management_shift_history import _at


class ManagementHistoryTimeEvidenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.truck = Equipment.objects.create(
            garage_number='21', equipment_type=EquipmentType.objects.create(name='Самосвал'),
        )
        cls.excavator = Equipment.objects.create(
            garage_number='9', equipment_type=EquipmentType.objects.create(name='Экскаватор'),
        )
        cls.point = DumpPoint.objects.create(name='Отвал')
        cls.rock = RockType.objects.create(name='Руда', density=2)
        role = Role.objects.create(code='excavator_operator', name='Машинист')
        cls.operator = Employee.objects.create(full_name='Тест', status=Employee.Status.ACTIVE)
        cls.access = EmployeeAccess.objects.create(role=role, employee=cls.operator)
        cls.night = EmployeeShift.objects.create(
            employee=cls.operator, equipment=cls.excavator, shift_type=ShiftType.NIGHT,
            workplace_code=role.code, opened_at=_at(26, 19), closed_at=_at(27, 7),
        )

    def test_live_fleet_moves_a_closed_machine_without_showing_receipt_time_as_action(self):
        self.night.closed_at = _at(27, 1)
        self.night.save(update_fields=['closed_at'])
        for sequence, action, at in ((1, 'opened', self.night.opened_at), (2, 'closed', self.night.closed_at)):
            OfflineFieldEvent.objects.create(
                actor=self.operator, access=self.access, role_code='excavator_operator', shift=self.night,
                event_id=f'fleet-{action}', event_type=f'excavator.shift.{action}', device_id='test', sequence=sequence,
                occurred_at=at, received_at=at, status=OfflineFieldEventStatus.ACCEPTED,
                result_payload={'time_source': 'server_receipt'},
            )
        for as_of, key, label in ((_at(27, 0, 59), 'open', 'Открыта'), (_at(27, 1), 'outside', 'Закрыта')):
            with self.subTest(as_of=as_of):
                group = build_live_fleet(as_of)['groups'][0]
                self.assertEqual(group['total'], 1)
                self.assertEqual([(bucket['key'], row['status_label']) for bucket in group['buckets']
                                  for row in bucket['rows']], [(key, label)])

    def trip(self, **times):
        return Trip.objects.create(
            truck=self.truck, excavator=self.excavator, rock_type=self.rock, dump_point=self.point,
            loading_shift=self.night, status=TripStatus.COMPLETED, **times,
        )

    def events(self, equipment):
        history = build_shift_history(date(2026, 11, 26), ShiftType.NIGHT, equipment.pk)
        return {event.kind: event for event in history['events'] if event.kind in ('trip', 'unload')}

    def test_overview_volumes_reconcile_at_midnight_and_at_the_current_cutoff(self):
        sent, received = _at(26, 23, 50), _at(27, 0, 5)
        trip = self.trip(loaded_at=received, load_time_source='server_receipt', completed_at=_at(27, 0, 10),
                         unload_time_source='driver_device', volume_m3=Decimal('19.75'))
        for index in (1, 2):
            OfflineFieldEvent.objects.create(
                trip=trip, event_id=f'late-{index}', actor=self.operator, access=self.access,
                role_code='excavator_operator', device_id='stand', sequence=index,
                event_type='excavator.trip.loaded', occurred_at=sent, received_at=received,
                status=OfflineFieldEventStatus.ACCEPTED, result_payload={'time_source': 'server_receipt'},
            )
        loads = [
            trip, self.trip(volume_m3=Decimal('2.25')),
            self.trip(loaded_at=_at(26, 6), load_time_source='driver_device', volume_m3=Decimal('3')),
            self.trip(loaded_at=_at(27, 2), load_time_source='driver_device', volume_m3=Decimal('4')),
            self.trip(loaded_at=sent, load_time_source='driver_device'),
        ]
        sources = (
            {'key': 'loaded', 'rows': [{'equipment_id': self.excavator.pk}]},
            {'key': 'completed', 'rows': [{'equipment_id': self.truck.pk}]},
        )
        completions = [{'id': trip.pk, 'truck_id': self.truck.pk, 'volume_m3': trip.volume_m3}]
        data, profile = equipment_hour_breakdown(date(2026, 11, 26), _at(27, 1, 15), sources, loads, completions)
        buckets = data['equipment'][sources[0]['rows'][0]['hours_key']]
        self.assertEqual(buckets[16], {'count': 2, 'missing': 1, 'volume': Decimal('19.75')})
        self.assertEqual({key: buckets[key]['volume'] for key in ('unknown', 'outside', 'ahead')},
                         {'unknown': Decimal('2.25'), 'outside': 3, 'ahead': 4})
        self.assertEqual(sum(bucket['volume'] for bucket in buckets.values()), 29)
        self.assertEqual(sum(bucket['count'] for bucket in buckets.values()), 5)
        self.assertEqual(data['equipment'][sources[1]['rows'][0]['hours_key']][17]['volume'], Decimal('19.75'))
        self.assertEqual((profile['peak']['label'], profile['unplaced'], profile['missing_volume']), ('23:00', 3, 1))
        self.assertEqual(data['shifts'][1]['hours'][-1]['label'], '01:00')
        self.assertTrue(data['shifts'][1]['hours'][-1]['current'])

    def test_overview_hides_hourly_data_for_a_machine_with_an_out_of_scope_contributor(self):
        outside = Employee.objects.create(full_name='За пределами участка')
        shift = EmployeeShift.objects.create(employee=outside, equipment=self.excavator, shift_type=ShiftType.DAY,
                                             opened_at=_at(26, 7), closed_at=_at(26, 19))
        visible = self.trip(volume_m3=Decimal('30'))
        other = self.trip(volume_m3=Decimal('10'))
        other.loading_shift = shift
        other.save(update_fields=['loading_shift'])
        row = {'equipment_id': self.excavator.pk, 'card_url': '/detail/'}
        sources = ({'key': 'loaded', 'rows': [row]}, {'key': 'completed', 'rows': []})
        data, profile = equipment_hour_breakdown(
            date(2026, 11, 26), _at(27, 7), sources, [visible, other], [], employee_scope=[self.operator.pk],
        )
        self.assertEqual(data['equipment'], {})
        self.assertNotIn('hours_key', row)
        self.assertFalse(row['card_url'])
        self.assertIsNone(profile)

    def test_free_bucket_keeps_original_device_timestamp_for_both_machines(self):
        receipt_time = _at(27, 1, 15)
        trip = self.trip(loaded_at=receipt_time, load_time_source='excavator_device')
        OfflineFieldEvent.objects.create(
            actor=self.operator, access=self.access, role_code='excavator_operator', shift=self.night,
            trip=trip, event_id='accepted-free-bucket', event_type='excavator.free_bucket.loaded',
            device_id='test', sequence=1, occurred_at=_at(27, 9), received_at=receipt_time,
            status=OfflineFieldEventStatus.ACCEPTED, result_payload={'time_source': 'server_receipt'},
        )
        for equipment in (self.excavator, self.truck):
            with self.subTest(equipment=equipment.pk):
                event = self.events(equipment)['trip']
                self.assertEqual(event.at, _at(27, 9))
                self.assertEqual((event.registration_label, event.registered_at), ('Получено сервером', receipt_time))

    def test_late_upload_preserves_the_action_and_separate_server_timestamp(self):
        sent = _at(26, 23, 50)
        received = _at(27, 11, 20)
        self.trip(loaded_at=sent, load_time_source='excavator_device', load_received_at=received)
        for equipment in (self.excavator, self.truck):
            with self.subTest(equipment=equipment.pk):
                event = self.events(equipment)['trip']
                self.assertEqual((event.at, event.registered_at), (sent, received))

    def test_receipt_saved_after_midnight_keeps_dispatch_in_the_previous_hour(self):
        sent = _at(26, 23, 50)
        received = _at(27, 0, 5)
        trip = self.trip(loaded_at=received, load_time_source='server_receipt', load_received_at=received)
        for index, (status, kind, device_time, receipt_time) in enumerate([
            (OfflineFieldEventStatus.ACCEPTED, 'excavator.trip.loaded', sent, received),
            (OfflineFieldEventStatus.CONFLICT, 'excavator.trip.loaded', _at(26, 23, 25), received),
            (OfflineFieldEventStatus.ACCEPTED, 'excavator.trip.loaded.cancelled', _at(26, 23, 30), received),
            (OfflineFieldEventStatus.ACCEPTED, 'excavator.trip.loaded', _at(27, 0, 8), _at(27, 0, 10)),
        ], start=1):
            OfflineFieldEvent.objects.create(
                event_id=f'dispatch-{index}', event_type=kind, trip=trip, shift=self.night,
                actor=self.operator, access=self.access, role_code='excavator_operator',
                device_id='test', sequence=index, occurred_at=device_time, received_at=receipt_time,
                status=status, result_payload={'time_source': 'server_receipt'},
            )
        for equipment in (self.excavator, self.truck):
            history = build_shift_history(date(2026, 11, 26), ShiftType.NIGHT, equipment.pk)
            dispatch, = [event for event in history['events'] if event.kind == 'trip']
            self.assertEqual((dispatch.at, dispatch.registered_at), (sent, received))
            self.assertEqual(dict(dispatch.details)['Получено сервером'], '27.11 00:05:00')
            self.assertEqual(history['sent_count'], 1)

    def test_manual_cycle_uses_its_device_time_for_the_previous_trips_unload(self):
        action_at = _at(26, 23, 54)
        received = _at(27, 0, 9)
        previous = self.trip(completed_at=received, unload_time_source='driver_device')
        next_trip = self.trip()
        role = Role.objects.create(code='driver', name='Водитель')
        access = EmployeeAccess.objects.create(role=role, employee=self.operator)
        OfflineFieldEvent.objects.create(
            event_id='cycle-advanced', event_type='driver.trip.loaded', trip=next_trip,
            actor=self.operator, access=access, role_code='driver',
            device_id='driver-test', sequence=1, occurred_at=action_at, received_at=received,
            status=OfflineFieldEventStatus.ACCEPTED, result_payload={'time_source': 'server_receipt'},
        )
        TripClientAction.objects.create(
            trip=previous, actor=self.operator, action_type='driver_manual_cycle_advanced',
            client_action_id='cycle-advanced',
        )
        unload = self.events(self.truck)['unload']
        self.assertEqual((unload.at, unload.registered_at), (action_at, received))

    def test_legacy_creation_does_not_supply_a_load_or_unload_time(self):
        trip = self.trip(completed_at=_at(27, 2))
        Trip.objects.filter(pk=trip.pk).update(created_at=_at(26, 22))
        events = self.events(self.truck)
        load, unload = events['trip'], events['unload']
        self.assertIsNone(load.at)
        self.assertEqual((load.registration_label, load.registered_at), ('Создание записи о рейсе', _at(26, 22)))
        self.assertIsNone(unload.at)
        self.assertIsNone(unload.registered_at)

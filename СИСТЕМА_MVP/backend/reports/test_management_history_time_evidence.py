from datetime import date

from django.test import TestCase

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from shifts.models import EmployeeShift, ShiftType
from trips.models import Trip, TripClientAction, TripStatus
from users.models import Employee, EmployeeAccess, Role

from .management_shift_history import build_shift_history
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

    def trip(self, **times):
        return Trip.objects.create(
            truck=self.truck, excavator=self.excavator, rock_type=self.rock, dump_point=self.point,
            loading_shift=self.night, status=TripStatus.COMPLETED, **times,
        )

    def events(self, equipment):
        history = build_shift_history(date(2026, 11, 26), ShiftType.NIGHT, equipment.pk)
        return {event.kind: event for event in history['events'] if event.kind in ('trip', 'unload')}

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

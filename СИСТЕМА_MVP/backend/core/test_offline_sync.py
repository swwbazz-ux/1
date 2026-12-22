import json
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import mock

from django.db import close_old_connections, connection, transaction
from django.core.management.color import no_style
from django.apps import apps
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from assignments.models import (
    AssignmentStatus,
    ExcavatorDumpPointSetting,
    ExcavatorPlacement,
    HaulAssignment,
    HaulAssignmentAction,
)
from core.models import OfflineFieldEvent, OfflineFieldEventConflict, OfflineFieldEventStatus
from core.offline_sync import normalize_offline_event
from downtimes.models import DowntimeEvent, DowntimeReason
from trips import tests as trip_fixtures
from trips.models import (
    FreeBucketAcceptance,
    FreeBucketAcceptanceStatus,
    Trip,
    TripClientAction,
    TripStatus,
)
from trips.views import finalize_trip_unloaded
from references.models import DumpPoint


@override_settings(EXCAVATOR_MANUAL_LOADING_ENABLED=True)
class OfflineEventSyncTests(TestCase):
    """Contract tests for durable receipts, chronology and local trip mapping."""

    create_registered_driver_shift = (
        trip_fixtures.ExcavatorWorkServerIntegrationTests.create_registered_driver_shift
    )

    def setUp(self):
        trip_fixtures.ExcavatorWorkServerIntegrationTests.setUp(self)
        self.url = reverse('offline_events_sync')
        from shifts.models import EmployeeShift

        self.shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        self.assignment = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )

    def load_event(self, event_id='load-1', sequence=1, **changes):
        occurred_at = changes.pop('occurred_at', timezone.now())
        event = {
            'event_id': event_id,
            'event_type': 'excavator.trip.loaded',
            'format_version': 1,
            'actor_id': self.operator.id,
            'access_id': self.access.id,
            'role_code': 'excavator_operator',
            'occurred_at': occurred_at.isoformat(),
            'sequence': sequence,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'local_trip_id': f'local-{event_id}',
            'context_snapshot': {
                'actor_id': self.operator.id,
                'access_id': self.access.id,
                'role_code': 'excavator_operator',
            },
            'payload': {
                'truck_id': self.truck.id,
                'assignment_id': self.assignment.id,
                'dump_point_id': self.dump_point.id,
                'rock_type_id': self.rock.id,
                'manual_control': True,
                'loading_horizon': '125',
                'loading_block': '4',
            },
        }
        event.update(changes)
        return event

    def sync(self, events, *, client=None, role_code='excavator_operator', device_id='device-test-001'):
        return (client or self.client).post(
            self.url,
            data=json.dumps({
                'protocol_version': 1,
                'actor_id': self.operator.id if role_code == 'excavator_operator' else self.driver.id,
                'access_id': self.access.id if role_code == 'excavator_operator' else self.driver_access.id,
                'role_code': role_code,
                'device_id': device_id,
                'events': events,
            }),
            content_type='application/json',
        )

    def test_autonomous_excavator_shift_reconciles_face_load_and_downtime_once(self):
        from downtimes.models import DowntimeEvent
        from shifts.models import EmployeeShift

        began = timezone.now() - timedelta(minutes=5)
        self.shift.opened_at = began - timedelta(hours=12)
        self.shift.closed_at = began - timedelta(minutes=1)
        self.shift.end_fuel = 100
        self.shift.end_engine_hours = 1200
        self.shift.save()
        transfer = DowntimeReason.objects.filter(name='Перегон экскаватора').first()
        self.assertIsNotNone(transfer)
        ExcavatorPlacement.objects.update_or_create(
            excavator=self.excavator,
            defaults={'loading_horizon': '75', 'loading_block': '52', 'work_rock_type': self.rock,
                      'work_dump_point': self.dump_point}
        )

        def event(event_id, event_type, seq, payload, dependencies):
            return {
                'event_id': event_id, 'event_type': 'excavator.' + event_type, 'format_version': 1,
                'occurred_at': (began + timedelta(seconds=seq)).isoformat(),
                'sequence': seq, 'shift_id': None, 'equipment_id': self.excavator.id,
                'depends_on': dependencies,
                'payload': {'local_shift_id': 'local-exc-shift', **payload},
            }

        opened = event('local-exc-shift', 'shift.opened', 1, {'fuel_percent': 2, 'engine_hours': 1200}, [])
        context = event('local-face', 'work_context.changed', 2, {
            'rock_type_id': self.rock.id, 'dump_point_ids': [self.dump_point.id],
            'loading_horizon': '75', 'loading_block': '53'
        }, ['local-exc-shift'])
        load = event('local-load', 'trip.loaded', 3, {
            'assignment_id': self.assignment.id, 'truck_id': self.truck.id,
            'dump_point_id': self.dump_point.id, 'rock_type_id': self.rock.id,
            'loading_horizon': '75', 'loading_block': '53',
        }, ['local-exc-shift', 'local-face'])
        load['local_trip_id'] = 'client-trip'
        started = event('local-downtime', 'downtime.started', 4, {
            'reason_id': self.reason.id
        }, ['local-exc-shift'])
        started['local_downtime_id'] = 'local-downtime'
        ended = event('local-downtime-end', 'downtime.ended', 5, {}, ['local-downtime'])
        ended['local_downtime_id'] = 'local-downtime'
        closed = event('local-exc-close', 'shift.closed', 6, {
            'fuel_percent': 2, 'engine_hours': 1201
        }, ['local-exc-shift', 'local-load', 'local-downtime-end'])
        batch = [opened, context, load, started, ended, closed]

        response = self.sync(batch)
        self.assertEqual(response.status_code, 200)
        results = response.json()['results']
        self.assertEqual([x['status'] for x in results], ['accepted'] * len(batch), results)
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(Trip.objects.get().loaded_at, began + timedelta(seconds=3))
        self.assertEqual(Trip.objects.get().loading_block, '53')
        downtime = DowntimeEvent.objects.get(equipment=self.excavator, reason=self.reason)
        self.assertEqual(downtime.started_at, began + timedelta(seconds=4))
        self.assertEqual(downtime.ended_at, began + timedelta(seconds=5))
        self.assertTrue(EmployeeShift.objects.filter(employee=self.operator, closed_at=began + timedelta(seconds=6)).exists())
        after = self.sync(batch).json()['results']
        self.assertEqual([x['status'] for x in after], ['deduplicated'] * len(batch), after)
        self.assertEqual(Trip.objects.count(), 1)

    def test_excavator_close_warning_resumes_original_envelope_and_time(self):
        self.shift.start_engine_hours = 100
        self.shift.save(update_fields=['start_engine_hours'])
        occurred_at = timezone.now()
        close = self.load_event(
            'warning-close', event_type='excavator.shift.closed', occurred_at=occurred_at,
            payload={'fuel_percent': 25, 'engine_hours': 113},
        )
        result = self.sync([close]).json()['results'][0]
        self.assertEqual(result['code'], 'confirmation_required', result)
        self.shift.refresh_from_db()
        self.assertIsNone(self.shift.closed_at)
        fingerprint = OfflineFieldEvent.objects.get(event_id='warning-close').fingerprint

        close['shift_close_confirmation'] = result['confirmation_token']
        with self.settings(EXCAVATOR_SHIFT_CLOSE_CONFIRMATION_MAX_AGE_SECONDS=-1):
            renewed = self.sync([close]).json()['results'][0]
        self.assertEqual(renewed['code'], 'confirmation_required', renewed)
        close['shift_close_confirmation'] = renewed['confirmation_token']
        accepted = self.sync([close]).json()['results'][0]
        self.assertEqual(accepted['status'], 'accepted', accepted)
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.closed_at, occurred_at)
        self.assertEqual(OfflineFieldEvent.objects.get(event_id='warning-close').fingerprint, fingerprint)
        self.assertEqual(self.sync([close]).json()['results'][0]['status'], 'deduplicated')

    def driver_client(self):
        client = Client()
        session = client.session
        session['employee_access_id'] = self.driver_access.id
        session.save()
        return client

    def driver_manual_event(self, event_id='driver-manual-load-1', sequence=1, **changes):
        placement, _ = ExcavatorPlacement.objects.update_or_create(
            excavator=self.excavator,
            defaults={
                'zone': ExcavatorPlacement.Zone.ACTIVE,
                'work_rock_type': self.rock,
                'work_dump_point': self.dump_point,
                'loading_horizon': '125',
                'loading_block': '4',
                'transport_distance_km': '4.20',
                'work_context_updated_at': timezone.now() - timedelta(minutes=1),
                'changed_by': self.operator,
            },
        )
        ExcavatorDumpPointSetting.objects.update_or_create(
            placement=placement,
            dump_point=self.dump_point,
            defaults={
                'position': 1,
                'transport_distance_km': '4.20',
                'changed_by': self.operator,
            },
        )
        occurred_at = changes.pop('occurred_at', timezone.now())
        event = {
            'event_id': event_id,
            'event_type': 'driver.trip.loaded',
            'format_version': 1,
            'actor_id': self.driver.id,
            'access_id': self.driver_access.id,
            'role_code': 'driver',
            'occurred_at': occurred_at.isoformat(),
            'sequence': sequence,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'local_trip_id': event_id,
            'context_snapshot': {
                'source': 'driver_manual',
                'authority_type': 'assignment',
                'assignment_id': self.assignment.id,
                'excavator_id': self.excavator.id,
                'excavator_label': str(self.excavator),
                'placement_id': placement.id,
                'placement_updated_at': placement.work_context_updated_at.isoformat(),
                'rock_type_id': self.rock.id,
                'rock_type_name': str(self.rock),
                'loading_horizon': '125',
                'loading_block': '4',
                'dump_points': [{
                    'id': self.dump_point.id,
                    'name': str(self.dump_point),
                    'transport_distance_km': '4.20',
                }],
                'selected_dump_point_id': self.dump_point.id,
                'selected_dump_point_name': str(self.dump_point),
                'selected_one_off': False,
            },
            'payload': {
                'manual_control': True,
                'truck_id': self.truck.id,
                'excavator_id': self.excavator.id,
                'dump_point_id': self.dump_point.id,
                'rock_type_id': self.rock.id,
                'placement_id': placement.id,
                'placement_updated_at': placement.work_context_updated_at.isoformat(),
                'loading_horizon': '125',
                'loading_block': '4',
                'transport_distance_km': '4.20',
                'assignment_id': self.assignment.id,
                'free_bucket_acceptance_id': None,
                'free_bucket_acceptance_local_id': None,
            },
        }
        event.update(changes)
        return event

    def driver_manual_cancel_event(
        self,
        loaded,
        event_id='driver-manual-load-cancel-1',
        sequence=2,
        *,
        trip_id=None,
        occurred_at=None,
    ):
        loaded_at = timezone.datetime.fromisoformat(loaded['occurred_at'])
        return {
            'event_id': event_id,
            'event_type': 'driver.trip.loaded.cancelled',
            'format_version': 1,
            'occurred_at': (occurred_at or loaded_at + timedelta(seconds=1)).isoformat(),
            'sequence': sequence,
            'depends_on': [] if trip_id else [loaded['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip_id,
            'local_trip_id': '' if trip_id else loaded['local_trip_id'],
            'context_snapshot': {
                'source': 'driver_manual',
                'selected_dump_point_id': loaded['payload']['dump_point_id'],
            },
            'payload': {
                'manual_control': True,
                'truck_id': self.truck.id,
                'excavator_id': loaded['payload']['excavator_id'],
                'dump_point_id': loaded['payload']['dump_point_id'],
            },
        }

    def driver_manual_complete_event(
        self,
        loaded,
        event_id='driver-manual-complete-1',
        sequence=2,
        *,
        trip_id=None,
        occurred_at=None,
    ):
        loaded_at = timezone.datetime.fromisoformat(loaded['occurred_at'])
        return {
            'event_id': event_id,
            'event_type': 'driver.trip.manual_completed',
            'format_version': 1,
            'occurred_at': (occurred_at or loaded_at + timedelta(minutes=1)).isoformat(),
            'sequence': sequence,
            'depends_on': [] if trip_id else [loaded['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip_id,
            'local_trip_id': '' if trip_id else loaded['local_trip_id'],
            'context_snapshot': {
                'source': 'driver_manual',
                'action': 'manual_completed',
                'selected_dump_point_id': loaded['payload']['dump_point_id'],
            },
            'payload': {
                'manual_control': True,
                'truck_id': self.truck.id,
                'excavator_id': loaded['payload']['excavator_id'],
                'dump_point_id': loaded['payload']['dump_point_id'],
            },
        }

    def driver_free_bucket_manual_event(
        self,
        event_id='driver-free-bucket-manual-load-1',
        sequence=1,
        *,
        requested_by=None,
        requesting_shift=None,
        accepted_at=None,
        occurred_at=None,
    ):
        from trips.free_bucket import canonical_free_bucket_work_context_snapshot

        event = self.driver_manual_event(
            event_id,
            sequence,
            occurred_at=occurred_at or timezone.now(),
        )
        accepted_at = accepted_at or (
            timezone.datetime.fromisoformat(event['occurred_at']) - timedelta(seconds=1)
        )
        acceptance = FreeBucketAcceptance.objects.create(
            client_acceptance_id=f'acceptance-{event_id}',
            truck=self.truck,
            excavator=self.excavator,
            operator=self.operator,
            loading_shift=self.shift,
            requested_by=requested_by,
            requesting_shift=requesting_shift,
            status=FreeBucketAcceptanceStatus.ACCEPTED,
            occurred_at=accepted_at,
            accepted_at=accepted_at,
            work_context_snapshot=canonical_free_bucket_work_context_snapshot(self.excavator),
        )
        event['context_snapshot']['authority_type'] = 'free_bucket'
        event['context_snapshot']['free_bucket_acceptance_id'] = acceptance.id
        event['payload']['assignment_id'] = None
        event['payload']['free_bucket_acceptance_id'] = acceptance.id
        return event, acceptance

    def assert_one_load_in_plan(self, trip):
        from shifts.services import aggregate_completed_trip_facts_by_shift

        self.assertEqual(trip.loading_shift_id, self.shift.id)
        self.assertEqual(trip.excavator_operator_id, self.operator.id)
        facts = aggregate_completed_trip_facts_by_shift(loading_shift_ids=[self.shift.id])['loading'][self.shift.id]
        self.assertEqual(facts['trip_count'], 1)
        self.assertGreater(trip.volume_m3, 0)
        self.assertEqual(facts['volume_m3'], trip.volume_m3)

    def test_driver_manual_load_is_durable_deduplicated_and_truthfully_attributed(self):
        event = self.driver_manual_event()
        first = self.sync([event], client=self.driver_client(), role_code='driver').json()['results'][0]

        self.assertEqual(first['status'], 'accepted', first)
        self.assertEqual(first['trip_origin'], 'driver_manual')
        trip = Trip.objects.get()
        self.assert_one_load_in_plan(trip)
        self.assertEqual(first['server_ids']['trip_id'], trip.id)
        self.assertEqual(trip.driver_id, self.driver.id)
        self.assertEqual(trip.driver_control_shift_id, self.truck_shift.id)
        self.assertTrue(trip.driver_participation_recorded)
        self.assertEqual(trip.load_time_source, 'driver_device')
        self.assertEqual(trip.excavator_id, self.excavator.id)
        self.assertEqual(trip.dump_point_id, self.dump_point.id)
        self.assertEqual(trip.rock_type_id, self.rock.id)
        self.assertTrue(TripClientAction.objects.filter(
            trip=trip,
            action_type='driver_manual_loaded',
            client_action_id=event['event_id'],
        ).exists())

        repeated = self.sync([event], client=self.driver_client(), role_code='driver').json()['results'][0]
        self.assertEqual(repeated['status'], 'deduplicated')
        self.assertEqual(Trip.objects.count(), 1)

    def test_driver_manual_load_before_operator_start_is_not_credited_to_a_later_shift(self):
        start = self._open_shift_context_earlier(timedelta(minutes=10))
        self.shift.opened_at = start + timedelta(minutes=5)
        self.shift.save(update_fields=['opened_at'])
        manual = self.driver_manual_event(occurred_at=start + timedelta(minutes=1))
        result = self.sync([manual], client=self.driver_client(), role_code='driver').json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get()
        self.assertIsNone(trip.loading_shift_id)
        self.assertIsNone(trip.excavator_operator_id)
        self.assertEqual(trip.driver_control_shift_id, self.truck_shift.id)

    def test_driver_load_synced_after_handover_credits_the_shift_at_load_time(self):
        from shifts.models import EmployeeShift

        start = self._open_shift_context_earlier(timedelta(minutes=10))
        manual = self.driver_manual_event(occurred_at=start + timedelta(minutes=1))
        self.shift.closed_at = start + timedelta(minutes=5)
        self.shift.save(update_fields=['closed_at'])
        EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, workplace_code='excavator_operator',
            opened_at=self.shift.closed_at, shift_type='night',
        )
        result = self.sync([manual], client=self.driver_client(), role_code='driver').json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assert_one_load_in_plan(Trip.objects.get())

    def test_driver_manual_load_skips_expired_operator_shift_awaiting_auto_close(self):
        manual = self.driver_manual_event()
        self.shift.opened_at -= timedelta(days=2)
        self.shift.save(update_fields=['opened_at'])
        result = self.sync([manual], client=self.driver_client(), role_code='driver').json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertIsNone(Trip.objects.get().loading_shift_id)

    def test_driver_load_without_operator_keeps_machine_but_no_shift_credit(self):
        self.shift.closed_at = timezone.now()
        self.shift.save(update_fields=['closed_at'])
        manual = self.driver_manual_event(occurred_at=self.shift.closed_at)
        result = self.sync([manual], client=self.driver_client(), role_code='driver').json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get()
        self.assertEqual(trip.excavator_id, self.excavator.id)
        self.assertIsNone(trip.loading_shift_id)
        self.assertIsNone(trip.excavator_operator_id)

    def test_operator_sync_after_driver_unloaded_does_not_duplicate_a_finished_cycle(self):
        start = self._open_shift_context_earlier(timedelta(minutes=20))
        manual = self.driver_manual_event(occurred_at=start + timedelta(minutes=1))
        end = self.driver_manual_complete_event(manual, occurred_at=start + timedelta(minutes=9))
        results = self.sync([manual, end], client=self.driver_client(), role_code='driver').json()['results']
        self.assertEqual([r['status'] for r in results], ['accepted', 'accepted'], results)
        original = Trip.objects.get()
        self.assertEqual(original.status, TripStatus.COMPLETED)
        event = self.load_event(occurred_at=start + timedelta(minutes=2))
        result = self.sync([event], device_id='late-excavator').json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(result['server_ids']['trip_id'], original.id)
        trip = Trip.objects.get()
        self.assertEqual(trip.completed_at, original.completed_at)
        self.assertEqual(trip.actual_dump_point_id, original.actual_dump_point_id)
        self.assertEqual(trip.load_time_source, 'driver_device')
        self.assert_one_load_in_plan(trip)

        next_load = self.load_event('next-cycle', 2, occurred_at=start + timedelta(minutes=14))
        next_load['payload']['load_intent'] = 'standard'
        fresh = self.sync([next_load], device_id='late-excavator').json()['results'][0]
        self.assertEqual(fresh['status'], 'accepted', fresh)
        self.assertNotEqual(fresh['server_ids']['trip_id'], original.id)
        self.assertEqual(Trip.objects.filter(loading_shift=self.shift).count(), 2)

    def test_driver_then_excavator_loads_are_one_physical_trip(self):
        manual = self.driver_manual_event('driver-first', 1)
        manual_result = self.sync(
            [manual], client=self.driver_client(), role_code='driver', device_id='driver-device',
        ).json()['results'][0]
        automatic = self.load_event(
            'excavator-after-driver',
            1,
            occurred_at=timezone.datetime.fromisoformat(manual['occurred_at']) + timedelta(seconds=1),
        )
        automatic_result = self.sync(
            [automatic], device_id='excavator-device',
        ).json()['results'][0]

        self.assertEqual(manual_result['status'], 'accepted', manual_result)
        self.assertEqual(automatic_result['status'], 'accepted', automatic_result)
        self.assertEqual(Trip.objects.count(), 1)
        trip = Trip.objects.get()
        self.assertEqual(manual_result['server_ids']['trip_id'], trip.id)
        self.assertEqual(automatic_result['server_ids']['trip_id'], trip.id)
        self.assertEqual(trip.excavator_operator_id, self.operator.id)
        self.assertEqual(trip.loading_shift_id, self.shift.id)
        self.assertEqual(trip.load_time_source, 'excavator_device')
        self.assert_one_load_in_plan(trip)
        self.assertEqual(
            set(TripClientAction.objects.filter(trip=trip).values_list('action_type', flat=True)),
            {'driver_manual_loaded', 'truck_loaded'},
        )

    def test_excavator_then_driver_loads_are_one_physical_trip(self):
        automatic = self.load_event('excavator-first', 1)
        automatic_result = self.sync([automatic], device_id='excavator-device').json()['results'][0]
        manual = self.driver_manual_event(
            'driver-after-excavator',
            1,
            occurred_at=timezone.datetime.fromisoformat(automatic['occurred_at']) + timedelta(seconds=1),
        )
        manual_result = self.sync(
            [manual], client=self.driver_client(), role_code='driver', device_id='driver-device',
        ).json()['results'][0]

        self.assertEqual(automatic_result['status'], 'accepted', automatic_result)
        self.assertEqual(manual_result['status'], 'accepted', manual_result)
        self.assertEqual(manual_result['trip_origin'], 'excavator')
        self.assertEqual(Trip.objects.count(), 1)
        trip = Trip.objects.get()
        self.assert_one_load_in_plan(trip)
        self.assertEqual(automatic_result['server_ids']['trip_id'], trip.id)
        self.assertEqual(manual_result['server_ids']['trip_id'], trip.id)
        self.assertEqual(trip.driver_id, self.driver.id)
        self.assertEqual(trip.driver_control_shift_id, self.truck_shift.id)
        self.assertTrue(trip.driver_participation_recorded)
        self.assertEqual(
            set(TripClientAction.objects.filter(trip=trip).values_list('action_type', flat=True)),
            {'driver_manual_loaded', 'truck_loaded'},
        )

    @override_settings(TRUCK_POST_UNLOAD_COOLDOWN_SECONDS=600)
    def test_offline_excavator_load_after_completed_trip_is_accepted_at_all_old_boundaries(self):
        for elapsed_seconds in (0, 1, 599, 600):
            with self.subTest(elapsed_seconds=elapsed_seconds):
                savepoint = transaction.savepoint()
                try:
                    occurred_at = timezone.now()
                    previous_trip = Trip.objects.create(
                        excavator=self.excavator,
                        truck=self.truck,
                        excavator_operator=self.operator,
                        driver=self.driver,
                        unloading_shift=self.truck_shift,
                        rock_type=self.rock,
                        dump_point=self.dump_point,
                        assigned_dump_point=self.dump_point,
                        actual_dump_point=self.dump_point,
                        status=TripStatus.COMPLETED,
                        loaded_at=occurred_at - timedelta(minutes=5),
                        completed_at=occurred_at - timedelta(seconds=elapsed_seconds),
                    )
                    event = self.load_event(
                        event_id=f'e2-offline-{elapsed_seconds}',
                        occurred_at=occurred_at,
                    )

                    result = self.sync([event]).json()['results'][0]

                    self.assertEqual(result['status'], 'accepted', result)
                    next_trip = Trip.objects.get(pk=result['server_ids']['trip_id'])
                    self.assertNotEqual(next_trip.pk, previous_trip.pk)
                    self.assertEqual(next_trip.loaded_at, occurred_at)
                    previous_trip.refresh_from_db()
                    self.assertEqual(previous_trip.status, TripStatus.COMPLETED)
                    repeated = self.sync([event]).json()['results'][0]
                    self.assertEqual(repeated['status'], 'deduplicated', repeated)
                    self.assertEqual(Trip.objects.count(), 2)
                finally:
                    transaction.savepoint_rollback(savepoint)

    def test_legacy_post_unload_cooldown_conflict_replays_original_event_once(self):
        occurred_at = timezone.now()
        previous_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            unloading_shift=self.truck_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            status=TripStatus.COMPLETED,
            loaded_at=occurred_at - timedelta(minutes=5),
            completed_at=occurred_at,
        )
        event = self.load_event(
            event_id='legacy-post-unload-cooldown',
            occurred_at=occurred_at + timedelta(seconds=1),
        )
        receipt = self._store_legacy_conflicted_event(
            event,
            received_at=occurred_at + timedelta(seconds=2),
            error_code='post_unload_cooldown',
            error_message='Возвращается к экскаватору · 10 мин.',
        )

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, 'accepted')
        self.assertEqual(receipt.occurred_at, timezone.datetime.fromisoformat(event['occurred_at']))
        next_trip = Trip.objects.get(pk=result['server_ids']['trip_id'])
        self.assertEqual(next_trip.loaded_at, timezone.datetime.fromisoformat(event['occurred_at']))
        previous_trip.refresh_from_db()
        self.assertEqual(previous_trip.status, TripStatus.COMPLETED)
        repeated = self.sync([event]).json()['results'][0]
        self.assertEqual(repeated['status'], 'deduplicated', repeated)
        self.assertEqual(Trip.objects.count(), 2)

    def _removed_cooldown_cancel_event(self, loaded, *, event_id, sequence, occurred_at, depends_on=None):
        return {
            'event_id': event_id,
            'event_type': 'excavator.trip.loaded.cancelled',
            'format_version': 1,
            'actor_id': self.operator.id,
            'access_id': self.access.id,
            'role_code': 'excavator_operator',
            'occurred_at': occurred_at.isoformat(),
            'sequence': sequence,
            'depends_on': list(depends_on if depends_on is not None else [loaded['event_id']]),
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'local_trip_id': loaded['local_trip_id'],
            'context_snapshot': dict(loaded.get('context_snapshot') or {}),
            'payload': {
                'local_trip_id': loaded['local_trip_id'],
                'truck_id': loaded['payload']['truck_id'],
            },
        }

    def _removed_cooldown_chain_fixture(self, prefix, *, first_sequence):
        occurred_at = timezone.now()
        root = self.load_event(
            event_id=f'{prefix}-root', sequence=first_sequence,
            occurred_at=occurred_at,
        )
        child = self._removed_cooldown_cancel_event(
            root,
            event_id=f'{prefix}-child',
            sequence=first_sequence + 1,
            occurred_at=occurred_at + timedelta(seconds=1),
        )
        grandchild = self.load_event(
            event_id=f'{prefix}-grandchild', sequence=first_sequence + 2,
            occurred_at=occurred_at + timedelta(seconds=2),
            depends_on=[child['event_id']],
            local_trip_id=f'local-{prefix}-grandchild',
        )
        received_times = {
            root['event_id']: occurred_at + timedelta(seconds=3),
            child['event_id']: occurred_at + timedelta(seconds=4),
            grandchild['event_id']: occurred_at + timedelta(seconds=5),
        }
        receipts = {
            root['event_id']: self._store_legacy_conflicted_event(
                root,
                received_at=received_times[root['event_id']],
                error_code='post_unload_cooldown',
                error_message='Возвращается к экскаватору · 10 мин.',
            ),
            child['event_id']: self._store_legacy_conflicted_event(
                child,
                received_at=received_times[child['event_id']],
                error_code='dependency_rejected',
                error_message='Предыдущее событие требует сверки или отклонено.',
            ),
            grandchild['event_id']: self._store_legacy_conflicted_event(
                grandchild,
                received_at=received_times[grandchild['event_id']],
                error_code='dependency_rejected',
                error_message='Предыдущее событие требует сверки или отклонено.',
            ),
        }
        return root, child, grandchild, receipts, received_times

    def test_removed_cooldown_replays_saved_dependency_chain_with_original_envelopes(self):
        occurred_at = timezone.now()
        previous_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            unloading_shift=self.truck_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            status=TripStatus.COMPLETED,
            loaded_at=occurred_at - timedelta(minutes=5),
            completed_at=occurred_at,
        )
        root = self.load_event(
            event_id='removed-cooldown-root', sequence=31,
            occurred_at=occurred_at + timedelta(seconds=1),
        )
        child = self._removed_cooldown_cancel_event(
            root,
            event_id='removed-cooldown-child',
            sequence=32,
            occurred_at=occurred_at + timedelta(seconds=2),
        )
        grandchild = self.load_event(
            event_id='removed-cooldown-grandchild', sequence=33,
            occurred_at=occurred_at + timedelta(seconds=3),
            depends_on=[child['event_id']],
            local_trip_id='local-removed-cooldown-grandchild',
        )
        received_times = {
            root['event_id']: occurred_at + timedelta(seconds=4),
            child['event_id']: occurred_at + timedelta(seconds=5),
            grandchild['event_id']: occurred_at + timedelta(seconds=6),
        }
        receipts = {
            root['event_id']: self._store_legacy_conflicted_event(
                root,
                received_at=received_times[root['event_id']],
                error_code='post_unload_cooldown',
                error_message='Возвращается к экскаватору · 10 мин.',
            ),
            child['event_id']: self._store_legacy_conflicted_event(
                child,
                received_at=received_times[child['event_id']],
                error_code='dependency_rejected',
                error_message='Предыдущее событие требует сверки или отклонено.',
            ),
            grandchild['event_id']: self._store_legacy_conflicted_event(
                grandchild,
                received_at=received_times[grandchild['event_id']],
                error_code='dependency_rejected',
                error_message='Предыдущее событие требует сверки или отклонено.',
            ),
        }

        results = self.sync([root, child, grandchild]).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted'] * 3, results)
        self.assertEqual(
            results[0]['conflict_recovery'],
            {
                'reason': 'removed_refusal',
                'original_code': 'post_unload_cooldown',
                'root_event_ids': [root['event_id']],
            },
        )
        for result in results[1:]:
            self.assertEqual(
                result['dependency_recovery'],
                {
                    'reason': 'removed_refusal_chain',
                    'root_event_ids': [root['event_id']],
                },
            )
        for event in (root, child, grandchild):
            receipt = receipts[event['event_id']]
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, 'accepted')
            self.assertEqual(receipt.occurred_at, timezone.datetime.fromisoformat(event['occurred_at']))
            self.assertEqual(receipt.received_at, received_times[event['event_id']])
            self.assertEqual(receipt.sequence, event['sequence'])
            self.assertEqual(receipt.depends_on, event['depends_on'])
            self.assertEqual(receipt.payload, event['payload'])
        trips = list(Trip.objects.exclude(pk=previous_trip.pk).order_by('loaded_at', 'id'))
        self.assertEqual(len(trips), 2)
        self.assertEqual(trips[0].status, TripStatus.CANCELLED)
        self.assertEqual(trips[1].status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trips[0].loaded_at, timezone.datetime.fromisoformat(root['occurred_at']))
        self.assertEqual(trips[0].cancelled_at, timezone.datetime.fromisoformat(child['occurred_at']))
        self.assertEqual(trips[1].loaded_at, timezone.datetime.fromisoformat(grandchild['occurred_at']))

        repeated = self.sync([root, child, grandchild]).json()['results']
        self.assertEqual([item['status'] for item in repeated], ['deduplicated'] * 3, repeated)
        self.assertEqual(Trip.objects.count(), 3)

    def test_removed_cooldown_child_stays_replayable_until_root_is_accepted(self):
        occurred_at = timezone.now()
        root = self.load_event(
            event_id='removed-cooldown-late-root', sequence=41, occurred_at=occurred_at,
        )
        child = self._removed_cooldown_cancel_event(
            root,
            event_id='removed-cooldown-early-child',
            sequence=42,
            occurred_at=occurred_at + timedelta(seconds=1),
        )
        root_receipt = self._store_legacy_conflicted_event(
            root,
            received_at=occurred_at + timedelta(seconds=2),
            error_code='post_unload_cooldown',
            error_message='Возвращается к экскаватору · 10 мин.',
        )
        child_receipt = self._store_legacy_conflicted_event(
            child,
            received_at=occurred_at + timedelta(seconds=3),
            error_code='dependency_rejected',
            error_message='Предыдущее событие требует сверки или отклонено.',
        )

        before_root = self.sync([child]).json()['results'][0]
        self.assertEqual(before_root['status'], 'conflict', before_root)
        self.assertEqual(before_root['code'], 'dependency_rejected')
        child_receipt.refresh_from_db()
        self.assertEqual(child_receipt.occurred_at, timezone.datetime.fromisoformat(child['occurred_at']))
        self.assertEqual(child_receipt.received_at, occurred_at + timedelta(seconds=3))

        root_result = self.sync([root]).json()['results'][0]
        child_result = self.sync([child]).json()['results'][0]

        self.assertEqual(root_result['status'], 'accepted', root_result)
        self.assertEqual(child_result['status'], 'accepted', child_result)
        self.assertEqual(child_result['dependency_recovery']['root_event_ids'], [root['event_id']])
        root_receipt.refresh_from_db()
        child_receipt.refresh_from_db()
        self.assertEqual(root_receipt.status, 'accepted')
        self.assertEqual(child_receipt.status, 'accepted')
        self.assertEqual(Trip.objects.get().status, TripStatus.CANCELLED)

    def test_removed_cooldown_chain_rejects_unrelated_dependency_and_envelope_change(self):
        occurred_at = timezone.now()
        root = self.load_event(
            event_id='removed-cooldown-negative-root', sequence=51, occurred_at=occurred_at,
        )
        unrelated = self.load_event(
            event_id='unrelated-conflict', sequence=52,
            occurred_at=occurred_at + timedelta(seconds=1),
        )
        child = self._removed_cooldown_cancel_event(
            root,
            event_id='removed-cooldown-negative-child',
            sequence=53,
            occurred_at=occurred_at + timedelta(seconds=2),
            depends_on=[root['event_id'], unrelated['event_id']],
        )
        self._store_legacy_conflicted_event(
            root,
            received_at=occurred_at + timedelta(seconds=3),
            error_code='post_unload_cooldown',
            error_message='Возвращается к экскаватору · 10 мин.',
        )
        self._store_legacy_conflicted_event(
            unrelated,
            received_at=occurred_at + timedelta(seconds=4),
            error_code='assignment_context_changed',
            error_message='Назначение изменилось.',
        )
        child_receipt = self._store_legacy_conflicted_event(
            child,
            received_at=occurred_at + timedelta(seconds=5),
            error_code='dependency_rejected',
            error_message='Предыдущее событие требует сверки или отклонено.',
        )

        root_result = self.sync([root]).json()['results'][0]
        blocked = self.sync([child]).json()['results'][0]
        tampered = json.loads(json.dumps(child))
        tampered['payload']['truck_id'] = self.truck.id + 1000
        rejected_tamper = self.sync([tampered]).json()['results'][0]
        rejected_foreign = self.sync([child], device_id='foreign-device').json()['results'][0]

        self.assertEqual(root_result['status'], 'accepted', root_result)
        self.assertEqual((blocked['status'], blocked['code']), ('conflict', 'dependency_rejected'))
        self.assertEqual((rejected_tamper['status'], rejected_tamper['code']), ('conflict', 'event_id_reused'))
        self.assertEqual((rejected_foreign['status'], rejected_foreign['code']), ('conflict', 'event_id_reused'))
        child_receipt.refresh_from_db()
        self.assertEqual(child_receipt.status, 'conflict')
        self.assertEqual(child_receipt.error_code, 'dependency_rejected')
        self.assertEqual(Trip.objects.count(), 1)

    def test_removed_cooldown_root_provenance_survives_concurrent_retry(self):
        root, child, grandchild, receipts, received_times = self._removed_cooldown_chain_fixture(
            'removed-cooldown-root-retry', first_sequence=61,
        )

        retry_results = []
        for _attempt in range(2):
            with mock.patch(
                'trips.trip_creation.create_loaded_waiting_unload_trip',
                side_effect=TimeoutError('temporary root lock'),
            ):
                retry_results.append(self.sync([root]).json()['results'][0])

        expected_retry_recovery = {
            'reason': 'removed_refusal',
            'original_code': 'post_unload_cooldown',
            'root_event_ids': [root['event_id']],
        }
        for retry_result in retry_results:
            self.assertEqual(
                (retry_result['status'], retry_result['code']),
                ('retry', 'concurrent_state_retry'),
                retry_result,
            )
            self.assertEqual(retry_result['retry_recovery'], expected_retry_recovery)
        root_retry = receipts[root['event_id']]
        root_retry.refresh_from_db()
        self.assertEqual(root_retry.result_payload['retry_recovery'], expected_retry_recovery)
        self.assertEqual(root_retry.occurred_at, timezone.datetime.fromisoformat(root['occurred_at']))
        self.assertEqual(root_retry.received_at, received_times[root['event_id']])

        tampered = json.loads(json.dumps(root))
        tampered['payload']['truck_id'] = self.truck.id + 1000
        rejected_tamper = self.sync([tampered]).json()['results'][0]
        rejected_foreign = self.sync([root], device_id='foreign-retry-device').json()['results'][0]
        self.assertEqual((rejected_tamper['status'], rejected_tamper['code']), ('conflict', 'event_id_reused'))
        self.assertEqual((rejected_foreign['status'], rejected_foreign['code']), ('conflict', 'event_id_reused'))
        root_retry.refresh_from_db()
        self.assertEqual(root_retry.status, 'retry')
        self.assertEqual(root_retry.result_payload['retry_recovery'], expected_retry_recovery)

        root_result = self.sync([root]).json()['results'][0]
        child_result = self.sync([child]).json()['results'][0]
        grandchild_result = self.sync([grandchild]).json()['results'][0]

        self.assertEqual(root_result['status'], 'accepted', root_result)
        self.assertEqual(root_result['conflict_recovery']['root_event_ids'], [root['event_id']])
        self.assertNotIn('retry_recovery', root_result)
        self.assertEqual(child_result['dependency_recovery']['root_event_ids'], [root['event_id']])
        self.assertEqual(grandchild_result['dependency_recovery']['root_event_ids'], [root['event_id']])

        repeated = self.sync([root, child, grandchild]).json()['results']
        self.assertEqual([item['status'] for item in repeated], ['deduplicated'] * 3, repeated)
        self.assertEqual(repeated[0]['conflict_recovery']['root_event_ids'], [root['event_id']])
        for event in (root, child, grandchild):
            receipt = receipts[event['event_id']]
            receipt.refresh_from_db()
            self.assertEqual(receipt.occurred_at, timezone.datetime.fromisoformat(event['occurred_at']))
            self.assertEqual(receipt.received_at, received_times[event['event_id']])
            self.assertEqual(receipt.sequence, event['sequence'])
            self.assertEqual(receipt.depends_on, event['depends_on'])
            self.assertEqual(receipt.payload, event['payload'])
            self.assertEqual(OfflineFieldEvent.objects.filter(event_id=event['event_id']).count(), 1)
            self.assertEqual(TripClientAction.objects.filter(client_action_id=event['event_id']).count(), 1)

    def test_removed_cooldown_child_provenance_survives_temporary_server_error(self):
        root, child, grandchild, receipts, received_times = self._removed_cooldown_chain_fixture(
            'removed-cooldown-child-retry', first_sequence=71,
        )
        root_result = self.sync([root]).json()['results'][0]
        self.assertEqual(root_result['status'], 'accepted', root_result)

        with mock.patch(
            'trips.free_bucket.close_free_bucket_acceptance_for_trip',
            side_effect=RuntimeError('temporary child service failure'),
        ):
            retry_result = self.sync([child]).json()['results'][0]

        self.assertEqual(
            (retry_result['status'], retry_result['code']),
            ('retry', 'temporary_server_error'),
            retry_result,
        )
        self.assertEqual(
            retry_result['retry_recovery'],
            {
                'reason': 'removed_refusal_chain',
                'original_code': 'post_unload_cooldown',
                'root_event_ids': [root['event_id']],
            },
        )
        child_retry = receipts[child['event_id']]
        child_retry.refresh_from_db()
        self.assertEqual(child_retry.result_payload['retry_recovery'], retry_result['retry_recovery'])
        self.assertEqual(child_retry.received_at, received_times[child['event_id']])

        child_result = self.sync([child]).json()['results'][0]
        grandchild_result = self.sync([grandchild]).json()['results'][0]
        self.assertEqual(child_result['status'], 'accepted', child_result)
        self.assertEqual(child_result['dependency_recovery']['root_event_ids'], [root['event_id']])
        self.assertNotIn('retry_recovery', child_result)
        self.assertEqual(grandchild_result['dependency_recovery']['root_event_ids'], [root['event_id']])

        repeated = self.sync([child, grandchild]).json()['results']
        self.assertEqual([item['status'] for item in repeated], ['deduplicated', 'deduplicated'])
        self.assertEqual(repeated[0]['dependency_recovery']['root_event_ids'], [root['event_id']])
        for event in (root, child, grandchild):
            self.assertEqual(OfflineFieldEvent.objects.filter(event_id=event['event_id']).count(), 1)
            self.assertEqual(TripClientAction.objects.filter(client_action_id=event['event_id']).count(), 1)

    def test_removed_cooldown_child_provenance_survives_trip_reference_pending(self):
        root, child, grandchild, receipts, received_times = self._removed_cooldown_chain_fixture(
            'removed-cooldown-reference-retry', first_sequence=81,
        )
        root_result = self.sync([root]).json()['results'][0]
        self.assertEqual(root_result['status'], 'accepted', root_result)
        root_receipt = receipts[root['event_id']]
        root_receipt.refresh_from_db()
        root_trip = root_receipt.trip
        self.assertIsNotNone(root_trip)
        OfflineFieldEvent.objects.filter(pk=root_receipt.pk).update(trip=None)

        retry_results = [
            self.sync([child]).json()['results'][0],
            self.sync([child]).json()['results'][0],
        ]
        expected_retry_recovery = {
            'reason': 'removed_refusal_chain',
            'original_code': 'post_unload_cooldown',
            'root_event_ids': [root['event_id']],
        }
        for retry_result in retry_results:
            self.assertEqual(
                (retry_result['status'], retry_result['code']),
                ('retry', 'trip_reference_pending'),
                retry_result,
            )
            self.assertEqual(retry_result['retry_recovery'], expected_retry_recovery)
        child_retry = receipts[child['event_id']]
        child_retry.refresh_from_db()
        self.assertEqual(child_retry.received_at, received_times[child['event_id']])
        self.assertEqual(child_retry.result_payload['retry_recovery'], expected_retry_recovery)

        OfflineFieldEvent.objects.filter(pk=root_receipt.pk).update(trip=root_trip)
        child_result = self.sync([child]).json()['results'][0]
        grandchild_result = self.sync([grandchild]).json()['results'][0]
        self.assertEqual(child_result['status'], 'accepted', child_result)
        self.assertEqual(child_result['dependency_recovery']['root_event_ids'], [root['event_id']])
        self.assertEqual(grandchild_result['status'], 'accepted', grandchild_result)
        self.assertEqual(grandchild_result['dependency_recovery']['root_event_ids'], [root['event_id']])
        self.assertEqual(TripClientAction.objects.filter(client_action_id=child['event_id']).count(), 1)
        self.assertEqual(TripClientAction.objects.filter(client_action_id=grandchild['event_id']).count(), 1)

    def test_late_driver_manual_load_links_completed_excavator_trip(self):
        occurred_at = timezone.now() - timedelta(minutes=5)
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=occurred_at - timedelta(minutes=1))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            assigned_at=occurred_at - timedelta(minutes=1),
        )
        self.shift.refresh_from_db()
        self.truck_shift.refresh_from_db()
        self.assignment.refresh_from_db()
        automatic = self.load_event(
            'excavator-completed-before-driver',
            1,
            occurred_at=occurred_at,
        )
        automatic_result = self.sync(
            [automatic], device_id='excavator-completed-device',
        ).json()['results'][0]
        self.assertEqual(automatic_result['status'], 'accepted', automatic_result)
        trip = Trip.objects.get(pk=automatic_result['server_ids']['trip_id'])
        automatic_at = timezone.datetime.fromisoformat(automatic['occurred_at'])
        completed_at = automatic_at + timedelta(minutes=2)
        self.assertTrue(finalize_trip_unloaded(
            trip,
            driver=self.driver,
            unloading_shift=self.truck_shift,
            occurred_at=completed_at,
        ))

        manual = self.driver_manual_event(
            'driver-arrived-after-completed-trip',
            1,
            occurred_at=automatic_at + timedelta(seconds=1),
        )
        result = self.sync(
            [manual],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-late-completed-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(result['trip_origin'], 'excavator')
        self.assertEqual(result['server_ids']['trip_id'], trip.id)
        self.assertEqual(Trip.objects.count(), 1)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.completed_at, completed_at)
        self.assertTrue(TripClientAction.objects.filter(
            trip=trip,
            action_type='driver_manual_loaded',
            client_action_id=manual['event_id'],
        ).exists())

    def _record_automatic_load_at(self, at, sequence, *, loading_block='4'):
        event = self.load_event(f'test-late-excavator-load-{sequence}', sequence, occurred_at=at)
        event['payload']['loading_block'] = loading_block
        event['sent_live'] = True
        with mock.patch.object(timezone, 'now', return_value=at + timedelta(seconds=3)):
            result = self.sync([event], device_id='test-late-excavator').json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        return Trip.objects.get(pk=result['server_ids']['trip_id'])

    def test_late_manual_cycles_complete_three_exact_excavator_trips(self):
        from trips.manual_loading import reconcile_expired_manual_trips

        self._open_shift_context_earlier(timedelta(hours=2))
        start = timezone.now() - timedelta(minutes=100)
        first = self._record_automatic_load_at(start, 1)
        # The driver still had control of this trip when it was loaded.
        first.driver_control_shift = self.truck_shift
        first.save(update_fields=['driver_control_shift'])
        second = self._record_automatic_load_at(start + timedelta(minutes=30), 2)
        reconcile_expired_manual_trips(now=start + timedelta(minutes=36))
        third = self._record_automatic_load_at(start + timedelta(minutes=61), 3)
        reconcile_expired_manual_trips(now=start + timedelta(minutes=67))
        fourth = self._record_automatic_load_at(start + timedelta(minutes=95), 4, loading_block='9')

        for trip in (first, second, third, fourth):
            trip.refresh_from_db()
        self.assertEqual(first.superseded_by_id, second.id)
        self.assertEqual([trip.status for trip in (first, second, third)], [TripStatus.UNCONTROLLED] * 3)
        self.assertEqual(fourth.status, TripStatus.LOADED_WAITING_UNLOAD)

        offsets = [
            (timedelta(minutes=6, seconds=37), timedelta(minutes=14, seconds=41)),
            (timedelta(minutes=30, seconds=22), timedelta(minutes=43, seconds=37)),
            (timedelta(minutes=61, seconds=9), timedelta(minutes=72, seconds=12)),
        ]
        batch = []
        for index, (load_offset, complete_offset) in enumerate(offsets):
            manual = self.driver_manual_event(
                f'test-late-driver-load-{index}', 2 * index + 1, occurred_at=start + load_offset,
            )
            if batch:
                manual['depends_on'] = [batch[-1]['event_id']]
            completed = self.driver_manual_complete_event(
                manual, f'test-late-driver-completed-{index}', 2 * index + 2,
                occurred_at=start + complete_offset,
            )
            batch.extend([manual, completed])

        context = dict(client=self.driver_client(), role_code='driver', device_id='test-late-driver')
        results = self.sync(batch, **context).json()['results']
        self.assertEqual([row['status'] for row in results], ['accepted'] * 6, results)
        self.assertEqual(
            [row['server_ids']['trip_id'] for row in results],
            [first.id, first.id, second.id, second.id, third.id, third.id],
        )
        for trip, (_, complete_offset) in zip((first, second, third), offsets):
            trip.refresh_from_db()
            self.assertEqual(trip.status, TripStatus.COMPLETED)
            self.assertEqual(trip.unloading_shift_id, self.truck_shift.id)
            self.assertEqual(trip.completed_at, start + complete_offset)
        fourth.refresh_from_db()
        self.assertEqual(fourth.status, TripStatus.LOADED_WAITING_UNLOAD)

        repeated = self.sync(batch, **context).json()['results']
        self.assertEqual([row['status'] for row in repeated], ['deduplicated'] * 6, repeated)
        self.assertEqual(Trip.objects.count(), 4)

    def test_late_manual_completion_after_next_load_still_conflicts(self):
        from trips.manual_loading import reconcile_expired_manual_trips

        start = self._open_shift_context_earlier(timedelta(minutes=30)) + timedelta(minutes=1)
        first = self._record_automatic_load_at(start, 1)
        reconcile_expired_manual_trips(now=start + timedelta(minutes=6))
        second = self._record_automatic_load_at(start + timedelta(minutes=7), 2)

        manual = self.driver_manual_event(
            'test-driver-load-before-next-cycle', 1, occurred_at=start + timedelta(minutes=1),
        )
        completed = self.driver_manual_complete_event(
            manual, occurred_at=start + timedelta(minutes=9),
        )
        results = self.sync(
            [manual, completed], client=self.driver_client(), role_code='driver', device_id='test-next-cycle',
        ).json()['results']

        self.assertEqual(results[0]['status'], 'accepted', results)
        self.assertEqual(results[0]['server_ids']['trip_id'], first.id)
        self.assertEqual((results[1]['status'], results[1]['code']), ('conflict', 'manual_trip_not_open'))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, TripStatus.UNCONTROLLED)
        self.assertEqual(second.status, TripStatus.LOADED_WAITING_UNLOAD)

    def test_late_manual_completion_keeps_dispatcher_credit_separate(self):
        from trips.manual_loading import reconcile_expired_manual_trips
        from trips.models import DispatcherActionLog, DispatcherActionType

        start = self._open_shift_context_earlier(timedelta(minutes=30)) + timedelta(minutes=1)
        automatic = self._record_automatic_load_at(start, 1)
        reconcile_expired_manual_trips(now=start + timedelta(minutes=6))
        completed_at = start + timedelta(minutes=9)
        credited = Trip.objects.create(
            truck=self.truck, excavator=self.excavator, rock_type=self.rock, dump_point=self.dump_point,
            driver=self.driver, unloading_shift=self.truck_shift,
            status=TripStatus.COMPLETED, completed_at=completed_at,
        )
        DispatcherActionLog.objects.create(
            actor=self.operator, action_type=DispatcherActionType.MANUAL_TRIP,
            trip=credited, actor_role_code='dispatcher', reason='Сверка рейса',
        )

        manual = self.driver_manual_event(
            'test-driver-load-before-dispatcher-credit', 1, occurred_at=start + timedelta(minutes=1),
        )
        completed = self.driver_manual_complete_event(manual, occurred_at=completed_at)
        results = self.sync(
            [manual, completed], client=self.driver_client(), role_code='driver', device_id='test-credit',
        ).json()['results']

        self.assertEqual(results[0]['status'], 'accepted', results)
        self.assertEqual(results[0]['server_ids']['trip_id'], automatic.id)
        self.assertEqual((results[1]['status'], results[1]['code']), ('conflict', 'manual_trip_not_open'))
        self.assertEqual(list(Trip.objects.filter(status=TripStatus.COMPLETED)), [credited])

    def test_linked_open_automatic_trip_still_requires_ordinary_unload(self):
        start = self._open_shift_context_earlier(timedelta(minutes=30)) + timedelta(minutes=1)
        automatic = self._record_automatic_load_at(start, 1)
        manual = self.driver_manual_event(
            'test-current-driver-manual-link', 1, occurred_at=start + timedelta(minutes=1),
        )
        completed = self.driver_manual_complete_event(
            manual, occurred_at=start + timedelta(minutes=2),
        )
        results = self.sync(
            [manual, completed], client=self.driver_client(), role_code='driver', device_id='test-open-auto',
        ).json()['results']

        self.assertEqual(results[0]['status'], 'accepted', results)
        self.assertEqual(results[0]['server_ids']['trip_id'], automatic.id)
        self.assertEqual(
            (results[1]['status'], results[1]['code']), ('conflict', 'automatic_load_cannot_end_manual_mode'),
        )
        automatic.refresh_from_db()
        self.assertEqual(automatic.status, TripStatus.LOADED_WAITING_UNLOAD)

    def test_driver_manual_loads_over_an_excavator_trip_the_phone_never_saw_are_accepted(self):
        # Пересменка без сети (стенд координатора, 30.09.2026): на сервере висел
        # рейс, погруженный машинистом раньше, а водитель новой смены без связи
        # сделал две ручные погрузки. Обе отклонялись open_trip_changed. Раз
        # самосвал грузится снова, прежний рейс уже не везётся: он снимается с
        # контроля, погрузки принимаются.
        self._open_shift_context_earlier(timedelta(minutes=30))
        loaded_at = timezone.now() - timedelta(minutes=20)
        excavator_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=loaded_at,
            load_time_source='excavator_device',
        )
        TripClientAction.objects.create(
            action_type='truck_loaded', client_action_id='excavator-old-shift-load',
            trip=excavator_trip, actor=self.operator,
        )
        first = self.driver_manual_event('handover-manual-1', 1, occurred_at=loaded_at + timedelta(minutes=5))
        second = self.driver_manual_event('handover-manual-2', 2, occurred_at=loaded_at + timedelta(minutes=12))
        second['depends_on'] = [first['event_id']]
        results = self.sync(
            [first, second],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-handover-device',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'], results)
        excavator_trip.refresh_from_db()
        self.assertEqual(excavator_trip.status, TripStatus.UNCONTROLLED)
        self.assertEqual(excavator_trip.operationally_closed_at, loaded_at + timedelta(minutes=5))
        first_trip = Trip.objects.get(pk=results[0]['server_ids']['trip_id'])
        second_trip = Trip.objects.get(pk=results[1]['server_ids']['trip_id'])
        self.assertNotEqual(first_trip.id, excavator_trip.id)
        self.assertEqual(first_trip.status, TripStatus.COMPLETED)
        self.assertEqual(second_trip.status, TripStatus.LOADED_WAITING_UNLOAD)

    def test_excavator_first_merge_requires_same_assignment_identity(self):
        automatic = self.load_event('excavator-assignment-a', 1)
        automatic_at = timezone.datetime.fromisoformat(automatic['occurred_at'])
        automatic_result = self.sync(
            [automatic], device_id='excavator-assignment-device',
        ).json()['results'][0]
        self.assertEqual(automatic_result['status'], 'accepted', automatic_result)

        switched_at = automatic_at + timedelta(seconds=1)
        self.assignment.ended_at = switched_at
        self.assignment.save(update_fields=['ended_at'])
        replacement = HaulAssignment.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            assigned_by=self.operator,
            action=HaulAssignmentAction.ASSIGN,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=switched_at,
        )
        HaulAssignment.objects.filter(pk=replacement.pk).update(assigned_at=switched_at)
        replacement.refresh_from_db()

        manual = self.driver_manual_event(
            'driver-assignment-b',
            1,
            occurred_at=switched_at + timedelta(seconds=1),
        )
        manual['payload']['assignment_id'] = replacement.id
        manual['context_snapshot']['assignment_id'] = replacement.id
        result = self.sync(
            [manual],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-assignment-device',
        ).json()['results'][0]

        # Слияния нет (другое назначение), но и отказа больше нет (телефон —
        # истина, 30.09.2026): рейс машиниста снимается с контроля, погрузка
        # водителя — отдельный новый рейс.
        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(Trip.objects.count(), 2)
        excavator_trip = Trip.objects.get(pk=automatic_result['server_ids']['trip_id'])
        self.assertEqual(excavator_trip.status, TripStatus.UNCONTROLLED)
        self.assertNotEqual(result['server_ids']['trip_id'], excavator_trip.id)
        self.assertTrue(TripClientAction.objects.filter(
            action_type='driver_manual_loaded',
            client_action_id=manual['event_id'],
            trip_id=result['server_ids']['trip_id'],
        ).exists())

    def test_late_excavator_load_inside_own_trip_window_is_a_no_op(self):
        """Пункт 2 правила: опоздавший пакет попадает в окно СВОЕГО, уже известного рейса."""
        occurred_at = timezone.now() - timedelta(minutes=5)
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=occurred_at - timedelta(minutes=1))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            assigned_at=occurred_at - timedelta(minutes=1),
        )
        self.shift.refresh_from_db()
        self.truck_shift.refresh_from_db()
        self.assignment.refresh_from_db()
        first_automatic = self.load_event(
            'excavator-cycle-one',
            1,
            occurred_at=occurred_at,
        )
        first_at = timezone.datetime.fromisoformat(first_automatic['occurred_at'])
        first_result = self.sync(
            [first_automatic], device_id='excavator-cycle-one-device',
        ).json()['results'][0]
        self.assertEqual(first_result['status'], 'accepted', first_result)
        first_trip = Trip.objects.get(pk=first_result['server_ids']['trip_id'])
        completed_at = first_at + timedelta(minutes=2)
        self.assertTrue(finalize_trip_unloaded(
            first_trip,
            driver=self.driver,
            unloading_shift=self.truck_shift,
            occurred_at=completed_at,
        ))

        manual = self.driver_manual_event(
            'driver-cycle-two',
            1,
            occurred_at=completed_at + timedelta(seconds=1),
        )
        manual_result = self.sync(
            [manual],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-cycle-two-device',
        ).json()['results'][0]
        self.assertEqual(manual_result['status'], 'accepted', manual_result)
        second_trip = Trip.objects.get(pk=manual_result['server_ids']['trip_id'])
        second_loaded_at = second_trip.loaded_at

        # Пункт 2 правила: опоздавший пакет про ПЕРВЫЙ цикл (его время попадает
        # в окно уже известного рейса #1) — не создаёт дубль, не гасит рейс #2.
        delayed_old = self.load_event(
            'excavator-old-event-after-new-cycle',
            1,
            occurred_at=first_at + timedelta(seconds=1),
        )
        delayed_result = self.sync(
            [delayed_old], device_id='excavator-delayed-old-device',
        ).json()['results'][0]

        self.assertEqual(delayed_result['status'], 'accepted', delayed_result)
        self.assertEqual(delayed_result['server_ids']['trip_id'], first_trip.id)
        self.assertEqual(Trip.objects.count(), 2)
        second_trip.refresh_from_db()
        self.assertEqual(second_trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(second_trip.loaded_at, second_loaded_at)
        self.assertFalse(TripClientAction.objects.filter(
            trip=second_trip,
            action_type='truck_loaded',
            client_action_id=delayed_old['event_id'],
        ).exists())

    def test_late_excavator_load_in_gap_between_trips_is_recorded_historically(self):
        """Пункт 3 правила: опоздавший пакет попал в промежуток между рейсами.

        Между разгрузкой первого рейса и ручной погрузкой второго — большой
        разрыв. Событие про этот разрыв не трогает действующий рейс #2, а
        создаёт отдельный исторический рейс, сразу закрытый как
        непроконтролированный на момент начала #2.
        """
        occurred_at = timezone.now() - timedelta(minutes=40)
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=occurred_at - timedelta(minutes=1))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            assigned_at=occurred_at - timedelta(minutes=1),
        )
        self.shift.refresh_from_db()
        self.truck_shift.refresh_from_db()
        self.assignment.refresh_from_db()
        first_automatic = self.load_event('excavator-gap-cycle-one', 1, occurred_at=occurred_at)
        first_at = timezone.datetime.fromisoformat(first_automatic['occurred_at'])
        first_result = self.sync(
            [first_automatic], device_id='excavator-gap-cycle-one-device',
        ).json()['results'][0]
        self.assertEqual(first_result['status'], 'accepted', first_result)
        first_trip = Trip.objects.get(pk=first_result['server_ids']['trip_id'])
        completed_at = first_at + timedelta(minutes=2)
        self.assertTrue(finalize_trip_unloaded(
            first_trip,
            driver=self.driver,
            unloading_shift=self.truck_shift,
            occurred_at=completed_at,
        ))

        second_cycle_at = completed_at + timedelta(minutes=20)
        self.assignment.ended_at = second_cycle_at
        self.assignment.save(update_fields=['ended_at'])
        replacement = HaulAssignment.objects.create(
            excavator=self.excavator, truck=self.truck, assigned_by=self.operator,
            action=HaulAssignmentAction.ASSIGN, status=AssignmentStatus.ACCEPTED,
            accepted_at=second_cycle_at,
        )
        HaulAssignment.objects.filter(pk=replacement.pk).update(assigned_at=second_cycle_at)
        replacement.refresh_from_db()
        manual = self.driver_manual_event(
            'driver-gap-cycle-two',
            1,
            occurred_at=second_cycle_at,
        )
        # Другой цикл — другое назначение, иначе сервер сочтёт опоздавшее
        # событие машиниста той же самой погрузкой (merge_driver_trip) и
        # смёржит его в рейс #2 вместо создания исторической записи.
        manual['payload']['assignment_id'] = replacement.id
        manual['context_snapshot']['assignment_id'] = replacement.id
        manual_result = self.sync(
            [manual],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-gap-cycle-two-device',
        ).json()['results'][0]
        self.assertEqual(manual_result['status'], 'accepted', manual_result)
        second_trip = Trip.objects.get(pk=manual_result['server_ids']['trip_id'])

        late_at = completed_at + timedelta(minutes=10)
        delayed_gap = self.load_event('excavator-old-event-in-gap', 1, occurred_at=late_at)
        delayed_result = self.sync(
            [delayed_gap], device_id='excavator-delayed-gap-device',
        ).json()['results'][0]

        self.assertEqual(delayed_result['status'], 'accepted', delayed_result)
        historical_trip = Trip.objects.get(pk=delayed_result['server_ids']['trip_id'])
        self.assertNotIn(historical_trip.id, {first_trip.id, second_trip.id})
        self.assertEqual(historical_trip.status, TripStatus.UNCONTROLLED)
        self.assertEqual(historical_trip.loaded_at, late_at)
        self.assertEqual(historical_trip.operationally_closed_at, second_trip.loaded_at)
        second_trip.refresh_from_db()
        self.assertEqual(second_trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(Trip.objects.count(), 3)

    def test_newer_excavator_load_supersedes_stale_open_trip(self):
        """Пункт 1 правила: событие НЕ опоздавшее — оно новее действующего рейса.

        Машинист грузит самосвал, который сервер числит уже гружёным другим
        циклом; погрузка машиниста принята как истина, старый рейс закрыт как
        непроконтролированный (засчитан тому, кто грузил первым), создан
        новый рейс на текущего машиниста.
        """
        occurred_at = timezone.now() - timedelta(minutes=10)
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=occurred_at - timedelta(minutes=1))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            assigned_at=occurred_at - timedelta(minutes=1),
        )
        self.shift.refresh_from_db()
        self.truck_shift.refresh_from_db()
        self.assignment.refresh_from_db()

        manual = self.driver_manual_event('driver-newer-cycle', 1, occurred_at=occurred_at)
        manual_result = self.sync(
            [manual],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-newer-cycle-device',
        ).json()['results'][0]
        self.assertEqual(manual_result['status'], 'accepted', manual_result)
        stale_trip = Trip.objects.get(pk=manual_result['server_ids']['trip_id'])

        newer = self.load_event(
            'excavator-newer-than-stale-open-trip', 1,
            occurred_at=occurred_at + timedelta(minutes=5),
        )
        # Другие детали погрузки — иначе сервер сочтёт это подтверждением ТОЙ
        # ЖЕ самой погрузки (merge_driver_trip) и смёржит вместо замены рейса.
        newer['payload']['loading_block'] = '9'
        newer_result = self.sync([newer], device_id='excavator-newer-device').json()['results'][0]

        self.assertEqual(newer_result['status'], 'accepted', newer_result)
        new_trip = Trip.objects.get(pk=newer_result['server_ids']['trip_id'])
        self.assertNotEqual(new_trip.id, stale_trip.id)
        stale_trip.refresh_from_db()
        self.assertEqual(stale_trip.status, TripStatus.UNCONTROLLED)
        self.assertEqual(stale_trip.superseded_by_id, new_trip.id)
        self.assertEqual(new_trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(new_trip.excavator_operator_id, self.operator.id)

    def test_operator_first_free_bucket_binds_current_driver_on_manual_load(self):
        event, acceptance = self.driver_free_bucket_manual_event()
        result = self.sync(
            [event],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-free-bucket-bind-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        acceptance.refresh_from_db()
        self.assertEqual(acceptance.requested_by_id, self.driver.id)
        self.assertEqual(acceptance.requesting_shift_id, self.truck_shift.id)
        self.assertEqual(acceptance.status, FreeBucketAcceptanceStatus.USED)
        self.assertEqual(Trip.objects.count(), 1)

    def test_driver_manual_free_bucket_trip_can_reroute_to_active_directory_point(self):
        loaded, acceptance = self.driver_free_bucket_manual_event(
            event_id='driver-free-bucket-manual-reroute-load',
        )
        loaded_result = self.sync(
            [loaded],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-free-bucket-reroute-device',
        ).json()['results'][0]
        self.assertEqual(loaded_result['status'], 'accepted', loaded_result)
        trip = Trip.objects.get(pk=loaded_result['server_ids']['trip_id'])
        outside_point = DumpPoint.objects.create(name='Подсыпка у бульдозера')
        changed = {
            'event_id': 'driver-free-bucket-manual-reroute-point',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': (trip.loaded_at + timedelta(seconds=1)).isoformat(),
            'sequence': 2,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': outside_point.id,
                'expected_actual_dump_point_id': self.dump_point.id,
            },
        }

        changed_result = self.sync(
            [changed],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-free-bucket-reroute-device',
        ).json()['results'][0]

        self.assertEqual(changed_result['status'], 'accepted', changed_result)
        trip.refresh_from_db()
        self.assertEqual(trip.assigned_dump_point_id, self.dump_point.id)
        self.assertEqual(trip.actual_dump_point_id, outside_point.id)
        self.assertEqual(trip.dump_point_id, outside_point.id)
        acceptance.refresh_from_db()
        self.assertEqual(acceptance.used_trip_id, trip.id)

    def test_driver_cannot_consume_free_bucket_owned_by_another_shift(self):
        event, acceptance = self.driver_free_bucket_manual_event(
            event_id='driver-free-bucket-foreign-owner',
            requested_by=self.operator,
            requesting_shift=self.shift,
        )
        result = self.sync(
            [event],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-free-bucket-owner-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'conflict', result)
        self.assertEqual(result['code'], 'free_bucket_request_owner_changed')
        acceptance.refresh_from_db()
        self.assertEqual(acceptance.status, FreeBucketAcceptanceStatus.ACCEPTED)
        self.assertIsNone(acceptance.used_trip_id)
        self.assertEqual(Trip.objects.count(), 0)

    def test_driver_free_bucket_load_cannot_predate_acceptance(self):
        event_at = timezone.now()
        event, acceptance = self.driver_free_bucket_manual_event(
            event_id='driver-free-bucket-before-accept',
            occurred_at=event_at,
            accepted_at=event_at + timedelta(seconds=1),
        )
        result = self.sync(
            [event],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-free-bucket-time-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'conflict', result)
        self.assertEqual(result['code'], 'free_bucket_load_before_accept')
        acceptance.refresh_from_db()
        self.assertIsNone(acceptance.requested_by_id)
        self.assertIsNone(acceptance.requesting_shift_id)
        self.assertEqual(Trip.objects.count(), 0)

    def test_driver_manual_load_with_changed_context_is_accepted_with_server_context(self):
        # Бой 02.10.2026 (ТЕСТ-1, 5157): отказ «Настройки забоя изменились» терял
        # рейс водителя. Погрузка была — рейс записывается с контекстом сервера,
        # расхождение уходит в техлог.
        event = self.driver_manual_event()
        event['payload']['loading_block'] = '99'
        with self.assertLogs('core.offline_sync', level='WARNING') as logs:
            result = self.sync(
                [event], client=self.driver_client(), role_code='driver', device_id='driver-device',
            ).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(Trip.objects.get().loading_block, '4')
        self.assertTrue(any('manual_work_context_changed' in line for line in logs.output))

    def test_driver_manual_load_with_another_placement_is_accepted_with_server_context(self):
        event = self.driver_manual_event()
        event['payload']['placement_id'] = 999999
        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device',
        ).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get()
        self.assertEqual(trip.loading_block, '4')
        self.assertEqual(trip.dump_point_id, event['payload']['dump_point_id'])

    def test_driver_manual_load_accepts_old_context_marked_before_placement_change(self):
        # Боевой случай 25.09: водитель 43 отметил погрузку у ЭКС-4 с
        # действовавшими тогда настройками забоя. Пользователь штатно сменил
        # их уже ПОСЛЕ отметки, отметка дошла до сервера, когда там уже другие
        # настройки — но сама отметка сделана РАНЬШЕ их изменения, поэтому
        # рейс принимается со СТАРЫМИ настройками (теми, что были на месте
        # погрузки), а не отклоняется конфликтом.
        occurred_at = timezone.now() - timedelta(hours=1)
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=occurred_at - timedelta(minutes=1))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            assigned_at=occurred_at - timedelta(minutes=1),
        )
        self.shift.refresh_from_db()
        self.truck_shift.refresh_from_db()
        self.assignment.refresh_from_db()
        event = self.driver_manual_event(occurred_at=occurred_at)

        placement = ExcavatorPlacement.objects.get(excavator=self.excavator)
        placement.loading_block = '99'
        placement.work_context_updated_at = timezone.now() - timedelta(minutes=1)
        placement.save(update_fields=['loading_block', 'work_context_updated_at'])

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get()
        self.assertEqual(trip.loading_block, '4')
        self.assertEqual(trip.loading_horizon, '125')
        self.assertEqual(trip.rock_type_id, self.rock.id)

    def test_driver_manual_load_marked_after_placement_change_takes_server_context(self):
        # Симметричный случай: настройки забоя уже поменялись, а отметка
        # сделана ПОСЛЕ этого момента — телефон прислал устаревшие значения.
        # Раньше это был конфликт и рейс терялся; с 02.10.2026 рейс
        # записывается с действующими на сервере настройками.
        occurred_at = timezone.now()
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=occurred_at - timedelta(minutes=30))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            assigned_at=occurred_at - timedelta(minutes=30),
        )
        self.shift.refresh_from_db()
        self.truck_shift.refresh_from_db()
        self.assignment.refresh_from_db()
        event = self.driver_manual_event(occurred_at=occurred_at)

        placement = ExcavatorPlacement.objects.get(excavator=self.excavator)
        placement.loading_block = '99'
        placement.work_context_updated_at = occurred_at - timedelta(minutes=10)
        placement.save(update_fields=['loading_block', 'work_context_updated_at'])

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(Trip.objects.get().loading_block, '99')

    def test_driver_manual_load_accepts_context_resaved_with_same_values_before_mark(self):
        # Пересохранение формы забоя сдвигает placement_updated_at даже без
        # единого изменившегося значения (save_excavator_work_context ставит
        # эту метку всегда). Само по себе пересохранение — не конфликт: если
        # порода, горизонт и блок совпадают, рейс принимается как обычно.
        event = self.driver_manual_event()
        placement = ExcavatorPlacement.objects.get(excavator=self.excavator)
        placement.work_context_updated_at = timezone.now()
        placement.save(update_fields=['work_context_updated_at'])

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get()
        self.assertEqual(trip.loading_block, '4')
        self.assertEqual(trip.rock_type_id, self.rock.id)

    def test_driver_manual_load_with_now_invalid_rock_type_takes_server_rock(self):
        # Отметка сделана до изменения настроек, но порода, которая тогда
        # действовала, с тех пор деактивирована — её записать нельзя, а рейс
        # всё равно был: записывается с действующей породой забоя.
        from references.models import RockType

        occurred_at = timezone.now() - timedelta(hours=1)
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=occurred_at - timedelta(minutes=1))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            assigned_at=occurred_at - timedelta(minutes=1),
        )
        self.shift.refresh_from_db()
        self.truck_shift.refresh_from_db()
        self.assignment.refresh_from_db()
        event = self.driver_manual_event(occurred_at=occurred_at)

        retired_rock_id = self.rock.id
        RockType.objects.filter(pk=retired_rock_id).update(is_active=False)
        placement = ExcavatorPlacement.objects.get(excavator=self.excavator)
        new_rock = RockType.objects.create(name='Новая порода 25.09', density=self.rock.density)
        from references.models import TruckCapacityRule
        TruckCapacityRule.objects.create(equipment_model=self.truck.model, rock_type=new_rock, volume_m3='40.00')
        placement.work_rock_type = new_rock
        placement.work_context_updated_at = timezone.now() - timedelta(minutes=1)
        placement.save(update_fields=['work_rock_type', 'work_context_updated_at'])

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(Trip.objects.get().rock_type_id, new_rock.id)

    def _open_truck_downtime(self, name='ОФР v376', *, started_at):
        reason = DowntimeReason.objects.create(name=name, equipment_type=self.truck.equipment_type)
        return DowntimeEvent.objects.create(
            equipment=self.truck, employee=self.driver, reason=reason, started_at=started_at,
        )

    def test_manual_load_during_open_truck_downtime_closes_it_by_load_time(self):
        # Приёмка v375 (01.10.2026): «ОФР» открыт, ручной рейс без сети — сервер
        # отвечал equipment_downtime_active, рейс пропадал. Погрузка — факт:
        # простой закрывается её временем, рейс записывается.
        loaded_at = timezone.now()
        downtime = self._open_truck_downtime(started_at=loaded_at - timedelta(minutes=5))
        event = self.driver_manual_event('manual-during-downtime', occurred_at=loaded_at)

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-downtime-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(Trip.objects.count(), 1)
        downtime.refresh_from_db()
        self.assertEqual(downtime.ended_at, loaded_at)

    def test_downtime_started_after_the_load_stays_open(self):
        loaded_at = timezone.now() - timedelta(minutes=2)
        type(self.shift).objects.filter(
            pk__in=[self.shift.id, self.truck_shift.id],
        ).update(opened_at=loaded_at - timedelta(minutes=5))
        HaulAssignment.objects.filter(pk=self.assignment.id).update(assigned_at=loaded_at - timedelta(minutes=5))
        later = self._open_truck_downtime(started_at=loaded_at + timedelta(minutes=1))
        event = self.driver_manual_event('manual-before-downtime', occurred_at=loaded_at)

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-downtime-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        later.refresh_from_db()
        self.assertIsNone(later.ended_at)

    def _pending_assignment(self, *, effective_in):
        from assignments.services import schedule_haul_assignment

        pending, _ = schedule_haul_assignment(truck=self.truck, excavator=self.other_excavator)
        HaulAssignment.objects.filter(pk=pending.pk).update(effective_at=timezone.now() + effective_in)
        pending.refresh_from_db()
        return pending

    def _assignment_accept_event(self, assignment, event_id, sequence=1, occurred_at=None):
        return {
            'event_id': event_id,
            'event_type': 'driver.assignment.accepted',
            'format_version': 1,
            'occurred_at': (occurred_at or timezone.now()).isoformat(),
            'sequence': sequence,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'assignment_id': assignment.id},
        }

    def test_driver_accept_moves_the_truck_at_once_at_the_tap_time(self):
        # Решение 136 и владелец 02.10.2026: «ПРИНЯТЬ» = «Перейти сейчас».
        # Перевод применяется временем нажатия, а не через 5 минут.
        old = self.assignment
        pending = self._pending_assignment(effective_in=timedelta(minutes=4))
        tapped_at = timezone.now()
        result = self.sync(
            [self._assignment_accept_event(pending, 'assignment-accept-now', occurred_at=tapped_at)],
            client=self.driver_client(), role_code='driver', device_id='driver-assignment-device',
        ).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(result['assignment_status'], 'applied')
        pending.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        self.assertEqual(pending.accepted_at, tapped_at)
        self.assertEqual(pending.effective_at, tapped_at)
        self.assertEqual(old.ended_at, tapped_at)

    def test_accept_already_applied_by_the_deadline_is_not_a_conflict(self):
        pending = self._pending_assignment(effective_in=-timedelta(seconds=5))
        from assignments.services import reconcile_due_haul_assignments
        reconcile_due_haul_assignments(truck_id=self.truck.id)
        pending.refresh_from_db()
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        result = self.sync(
            [self._assignment_accept_event(pending, 'assignment-accept-late')],
            client=self.driver_client(), role_code='driver', device_id='driver-assignment-device',
        ).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(result['assignment_status'], 'already_final')

    def test_offline_accept_then_load_under_the_new_excavator_in_one_batch(self):
        # Без сети: «ПРИНЯТЬ», затем ручная погрузка под новый экскаватор. Очередь
        # идёт по sequence — перевод встаёт раньше погрузки, и она не падает на
        # «самосвал не назначен этому экскаватору».
        tapped_at = timezone.now() - timedelta(minutes=2)
        type(self.shift).objects.filter(pk__in=[self.shift.id, self.truck_shift.id]).update(
            opened_at=tapped_at - timedelta(minutes=10),
        )
        HaulAssignment.objects.filter(pk=self.assignment.id).update(assigned_at=tapped_at - timedelta(minutes=10))
        pending = self._pending_assignment(effective_in=timedelta(minutes=4))
        HaulAssignment.objects.filter(pk=pending.pk).update(assigned_at=tapped_at - timedelta(minutes=1))
        accept = self._assignment_accept_event(pending, 'batch-accept', sequence=1, occurred_at=tapped_at)
        load = self.driver_manual_event('batch-load-new', 2, occurred_at=tapped_at + timedelta(seconds=40))
        placement, _ = ExcavatorPlacement.objects.update_or_create(
            excavator=self.other_excavator,
            defaults={
                'zone': ExcavatorPlacement.Zone.ACTIVE,
                'work_rock_type': self.rock,
                'work_dump_point': self.dump_point,
                'loading_horizon': '125',
                'loading_block': '4',
                'transport_distance_km': '4.20',
                'work_context_updated_at': tapped_at - timedelta(minutes=30),
                'changed_by': self.operator,
            },
        )
        ExcavatorDumpPointSetting.objects.update_or_create(
            placement=placement, dump_point=self.dump_point,
            defaults={'position': 1, 'transport_distance_km': '4.20', 'changed_by': self.operator},
        )
        for container in (load['payload'], load['context_snapshot']):
            container['excavator_id'] = self.other_excavator.id
            container['assignment_id'] = pending.id
            container['placement_id'] = placement.id

        results = self.sync(
            [accept, load], client=self.driver_client(), role_code='driver', device_id='driver-batch-device',
        ).json()['results']

        by_id = {item['event_id']: item for item in results}
        self.assertEqual(by_id['batch-accept']['assignment_status'], 'applied', by_id)
        self.assertEqual(by_id['batch-load-new']['status'], 'accepted', by_id)
        trip = Trip.objects.get(pk=by_id['batch-load-new']['server_ids']['trip_id'])
        self.assertEqual(trip.excavator_id, self.other_excavator.id)
        pending.refresh_from_db()
        self.assertEqual(pending.effective_at, tapped_at)

    def test_manual_load_to_a_point_switched_off_in_the_catalog_is_recorded_on_it(self):
        # Координатор 02.10.2026: водитель ехал по устаревшему списку на точку,
        # которую уже выключили в справочнике. Телефон — истина: рейс на эту точку,
        # расхождение в техлог, не отказ manual_dump_point_not_allowed.
        retired = DumpPoint.objects.create(name='Закрытая точка v377', is_active=False)
        event = self.driver_manual_event('manual-retired-point')
        event['payload']['dump_point_id'] = retired.id
        event['context_snapshot']['selected_dump_point_id'] = retired.id
        with self.assertLogs('core.offline_sync', level='WARNING') as logs:
            result = self.sync(
                [event], client=self.driver_client(), role_code='driver', device_id='driver-retired-device',
            ).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(Trip.objects.get().dump_point_id, retired.id)
        self.assertTrue(any('выключена в справочнике' in line for line in logs.output))

    def test_rejected_trip_does_not_bury_the_next_trip_in_the_chain(self):
        # Бой 02.10.2026 (ТЕСТ-1, 5157→5159→5161): отказ первой погрузки тянул
        # её завершение, а оно — следующую погрузку. Своё завершение по-прежнему
        # ждёт свою погрузку, но новый рейс записывается.
        first = self.driver_manual_event('chain-first-load', 1)
        # Настоящий отказ первой погрузки: назначения, по которому она сделана, нет.
        first['payload']['assignment_id'] = 999999
        completed = self.driver_manual_complete_event(first, event_id='chain-first-complete', sequence=2)
        second = self.driver_manual_event(
            'chain-second-load', 3,
            occurred_at=timezone.datetime.fromisoformat(completed['occurred_at']) + timedelta(seconds=30),
        )
        second['depends_on'] = [completed['event_id']]

        results = self.sync(
            [first, completed, second], client=self.driver_client(), role_code='driver',
            device_id='driver-chain-device',
        ).json()['results']

        by_id = {item['event_id']: item for item in results}
        self.assertEqual(by_id['chain-first-load']['status'], 'conflict', by_id)
        self.assertEqual(by_id['chain-first-complete']['code'], 'dependency_rejected')
        self.assertEqual(by_id['chain-second-load']['status'], 'accepted', by_id)
        self.assertEqual(
            by_id['chain-second-load']['dependency_recovery'],
            {'reason': 'other_trip_rejected', 'ignored': ['chain-first-complete']},
        )

    def test_stored_downtime_refusal_is_reprocessed_with_the_same_event_id(self):
        # Телефон после v376 повторяет старые отказы с теми же ID: сервер их
        # обрабатывает заново, а не отдаёт сохранённый конфликт.
        # Настоящий отказ v375 воспроизводим через точку, которой на миг нет,
        # и записываем в квитанцию код тех дней.
        DumpPoint.objects.filter(pk=self.dump_point.id).update(is_active=False)
        event = self.driver_manual_event('manual-stored-refusal')
        ExcavatorDumpPointSetting.objects.filter(dump_point=self.dump_point).delete()
        first = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-replay-device',
        ).json()['results'][0]
        self.assertEqual(first['status'], 'conflict', first)
        OfflineFieldEvent.objects.filter(event_id='manual-stored-refusal').update(
            error_code='equipment_downtime_active',
        )
        DumpPoint.objects.filter(pk=self.dump_point.id).update(is_active=True)
        self.driver_manual_event('manual-stored-refusal')  # вернуть точку в настройки забоя

        replay = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-replay-device',
        ).json()['results'][0]

        self.assertEqual(replay['status'], 'accepted', replay)
        self.assertEqual(Trip.objects.count(), 1)

    def test_manual_load_rejects_separate_unload_after_point_change(self):
        changed_point = DumpPoint.objects.create(name='ККД ручного рейса')
        loaded = self.driver_manual_event('manual-chain-load', 1)
        loaded_at = timezone.datetime.fromisoformat(loaded['occurred_at'])
        point = {
            'event_id': 'manual-chain-point',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': (loaded_at + timedelta(seconds=1)).isoformat(),
            'sequence': 2,
            'depends_on': [loaded['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'local_trip_id': loaded['local_trip_id'],
            'context_snapshot': {
                'selected_dump_point_id': changed_point.id,
                'selected_dump_point_name': str(changed_point),
            },
            'payload': {
                'dump_point_id': changed_point.id,
                'expected_actual_dump_point_id': self.dump_point.id,
            },
        }
        unloaded = {
            'event_id': 'manual-chain-unload',
            'event_type': 'driver.trip.unloaded',
            'format_version': 1,
            'occurred_at': (loaded_at + timedelta(seconds=2)).isoformat(),
            'sequence': 3,
            'depends_on': [point['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'local_trip_id': loaded['local_trip_id'],
            'context_snapshot': {},
            'payload': {'local_trip_id': loaded['local_trip_id']},
        }

        results = self.sync(
            [unloaded, point, loaded],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-chain-device',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['conflict', 'accepted', 'accepted'])
        self.assertEqual(results[0]['code'], 'driver_manual_unload_not_required')
        self.assertEqual(Trip.objects.count(), 1)
        trip = Trip.objects.get()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.assigned_dump_point_id, self.dump_point.id)
        self.assertEqual(trip.actual_dump_point_id, changed_point.id)
        self.assertEqual(trip.dump_point_id, changed_point.id)
        self.assertEqual({item['server_ids']['trip_id'] for item in results[1:]}, {trip.id})

    def test_next_manual_swipe_finishes_previous_cycle_without_separate_unload(self):
        first = self.driver_manual_event('manual-cycle-first', 1)
        first_result = self.sync(
            [first],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-cycle-device',
        ).json()['results'][0]
        first_trip = Trip.objects.get(pk=first_result['server_ids']['trip_id'])
        self.assertEqual(first_trip.status, TripStatus.LOADED_WAITING_UNLOAD)

        second = self.driver_manual_event(
            'manual-cycle-second',
            2,
            occurred_at=timezone.datetime.fromisoformat(first['occurred_at']) + timedelta(minutes=3),
        )
        second['depends_on'] = [first['event_id']]
        second_result = self.sync(
            [second],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-cycle-device',
        ).json()['results'][0]

        self.assertEqual(second_result['status'], 'accepted', second_result)
        self.assertEqual(Trip.objects.count(), 2)
        first_trip.refresh_from_db()
        second_trip = Trip.objects.get(pk=second_result['server_ids']['trip_id'])
        self.assertEqual(first_trip.status, TripStatus.COMPLETED)
        self.assertEqual(first_trip.completed_at, timezone.datetime.fromisoformat(second['occurred_at']))
        self.assertEqual(Trip.objects.filter(loading_shift=self.shift).count(), 2)
        self.assertIsNotNone(first_trip.volume_m3)
        self.assertIsNotNone(first_trip.tonnage)
        self.assertEqual(second_trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertTrue(TripClientAction.objects.filter(
            trip=first_trip,
            action_type='driver_manual_cycle_advanced',
            client_action_id=second['event_id'],
        ).exists())

    def test_leaving_manual_mode_completes_exact_current_cycle_once(self):
        loaded = self.driver_manual_event('manual-cycle-to-exit', 1)
        ended = self.driver_manual_complete_event(loaded)

        results = self.sync(
            [ended, loaded],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-manual-exit-device',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        trip = Trip.objects.get()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.completed_at, timezone.datetime.fromisoformat(ended['occurred_at']))
        self.assertEqual(trip.unloading_shift_id, self.truck_shift.id)
        self.assertIsNotNone(trip.volume_m3)
        self.assertIsNotNone(trip.tonnage)
        self.assertTrue(TripClientAction.objects.filter(
            trip=trip,
            action_type='driver_manual_completed',
            client_action_id=ended['event_id'],
        ).exists())

        repeated = self.sync(
            [ended],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-manual-exit-device',
        ).json()['results'][0]
        self.assertEqual(repeated['status'], 'deduplicated')
        self.assertEqual(Trip.objects.count(), 1)

    def test_exact_manual_completion_does_not_wait_forever_for_missing_point_dependency(self):
        loaded = self.driver_manual_event('manual-cycle-missing-point-parent', 1)
        load_result = self.sync(
            [loaded],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-manual-missing-parent-device',
        ).json()['results'][0]
        trip = Trip.objects.get(pk=load_result['server_ids']['trip_id'])
        wait_reason = DowntimeReason.objects.get(name='Ожидание разгрузки')
        wait = DowntimeEvent.objects.create(
            equipment=self.truck,
            employee=self.driver,
            reason=wait_reason,
            started_at=trip.loaded_at + timedelta(seconds=1),
        )
        completed = self.driver_manual_complete_event(
            loaded,
            event_id='manual-complete-after-missing-point-parent',
            sequence=3,
            trip_id=trip.id,
            occurred_at=trip.loaded_at + timedelta(minutes=1),
        )
        completed['depends_on'] = ['missing-point-change-receipt']

        result = self.sync(
            [completed],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-manual-missing-parent-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(
            result['dependency_recovery']['ignored'],
            ['missing-point-change-receipt'],
        )
        trip.refresh_from_db()
        wait.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(wait.ended_at, trip.completed_at)

    def test_exact_automatic_unload_does_not_wait_forever_for_missing_point_dependency(self):
        loaded_at = timezone.now() - timedelta(minutes=2)
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            driver=self.driver,
            driver_control_shift=self.truck_shift,
            driver_participation_recorded=True,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=loaded_at,
        )
        TripClientAction.objects.create(
            action_type='truck_loaded',
            client_action_id='automatic-load-before-unload',
            trip=trip,
            actor=self.operator,
        )
        wait_reason = DowntimeReason.objects.get(name='Ожидание разгрузки')
        wait = DowntimeEvent.objects.create(
            equipment=self.truck,
            employee=self.driver,
            reason=wait_reason,
            started_at=loaded_at + timedelta(seconds=1),
        )
        unloaded_at = loaded_at + timedelta(minutes=1)
        event = {
            'event_id': 'automatic-unload-after-missing-point-parent',
            'event_type': 'driver.trip.unloaded',
            'format_version': 1,
            'occurred_at': unloaded_at.isoformat(),
            'sequence': 2,
            'depends_on': ['missing-point-change-receipt'],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'context_snapshot': {},
            'payload': {'trip_id': trip.id},
        }

        result = self.sync(
            [event],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-automatic-missing-parent-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(
            result['dependency_recovery']['ignored'],
            ['missing-point-change-receipt'],
        )
        trip.refresh_from_db()
        wait.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(wait.ended_at, trip.completed_at)
        self.assertGreaterEqual(trip.completed_at, unloaded_at)

    def test_local_manual_completion_still_waits_for_its_required_load_dependency(self):
        loaded = self.driver_manual_event('manual-load-still-required', 1)
        completed = self.driver_manual_complete_event(
            loaded,
            event_id='manual-complete-without-required-load',
            sequence=2,
        )

        result = self.sync(
            [completed],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-local-required-parent-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'retry', result)
        self.assertEqual(result['code'], 'dependency_pending')
        self.assertEqual(Trip.objects.count(), 0)

    def test_driver_manual_load_can_be_cancelled_by_exact_upward_swipe_event(self):
        loaded = self.driver_manual_event('driver-load-to-cancel', 1)
        cancelled = self.driver_manual_cancel_event(loaded)

        results = self.sync(
            [cancelled, loaded],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-cancel-device',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        trip = Trip.objects.get()
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        self.assertEqual({item['server_ids']['trip_id'] for item in results}, {trip.id})
        from shifts.services import aggregate_completed_trip_facts_by_shift
        self.assertEqual(trip.loading_shift_id, self.shift.id)
        self.assertFalse(aggregate_completed_trip_facts_by_shift(loading_shift_ids=[self.shift.id])['loading'])
        self.assertTrue(TripClientAction.objects.filter(
            trip=trip,
            action_type='driver_manual_loaded_cancel',
            client_action_id=cancelled['event_id'],
        ).exists())

        repeated = self.sync(
            [cancelled],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-cancel-device',
        ).json()['results'][0]
        self.assertEqual(repeated['status'], 'deduplicated')
        self.assertEqual(Trip.objects.count(), 1)

    def test_driver_manual_cancel_by_server_trip_rejects_second_distinct_event(self):
        loaded = self.driver_manual_event('driver-confirmed-load-to-cancel', 1)
        loaded_result = self.sync(
            [loaded],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-confirmed-cancel-device',
        ).json()['results'][0]
        trip = Trip.objects.get(pk=loaded_result['server_ids']['trip_id'])
        cancelled = self.driver_manual_cancel_event(
            loaded,
            'driver-confirmed-cancel',
            2,
            trip_id=trip.id,
        )
        accepted = self.sync(
            [cancelled],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-confirmed-cancel-device',
        ).json()['results'][0]
        self.assertEqual(accepted['status'], 'accepted', accepted)

        second = self.driver_manual_cancel_event(
            loaded,
            'driver-confirmed-cancel-again',
            3,
            trip_id=trip.id,
            occurred_at=timezone.datetime.fromisoformat(cancelled['occurred_at']) + timedelta(seconds=1),
        )
        rejected = self.sync(
            [second],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-confirmed-cancel-device',
        ).json()['results'][0]
        self.assertEqual(rejected['status'], 'conflict', rejected)
        self.assertEqual(rejected['code'], 'trip_not_cancellable')
        self.assertEqual(Trip.objects.count(), 1)

    def test_driver_cannot_cancel_trip_claimed_by_actual_excavator_load(self):
        loaded = self.driver_manual_event('driver-load-claimed-by-excavator', 1)
        driver_result = self.sync(
            [loaded],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-claimed-device',
        ).json()['results'][0]
        automatic = self.load_event(
            'excavator-claims-driver-load',
            1,
            occurred_at=timezone.datetime.fromisoformat(loaded['occurred_at']) + timedelta(milliseconds=500),
        )
        automatic_result = self.sync(
            [automatic],
            device_id='excavator-claims-device',
        ).json()['results'][0]
        self.assertEqual(automatic_result['server_ids']['trip_id'], driver_result['server_ids']['trip_id'])

        cancelled = self.driver_manual_cancel_event(
            loaded,
            'driver-cancel-after-actual-load',
            2,
            trip_id=driver_result['server_ids']['trip_id'],
        )
        result = self.sync(
            [cancelled],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-claimed-device',
        ).json()['results'][0]
        self.assertEqual(result['status'], 'conflict', result)
        self.assertEqual(result['code'], 'automatic_load_cannot_be_cancelled_by_driver')
        self.assertEqual(Trip.objects.get().status, TripStatus.LOADED_WAITING_UNLOAD)

    def test_exact_retry_is_deduplicated_and_payload_reuse_is_conflict(self):
        event = self.load_event()
        first = self.sync([event])
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()['results'][0]['status'], 'accepted')
        trip = Trip.objects.get()
        self.assertEqual(trip.loaded_at, timezone.datetime.fromisoformat(event['occurred_at']))
        self.assertIsNotNone(trip.load_received_at)
        self.assertEqual(trip.load_time_source, 'excavator_device')

        repeated = self.sync([event])
        self.assertEqual(repeated.json()['results'][0]['status'], 'deduplicated')
        self.assertEqual(Trip.objects.count(), 1)

        altered = json.loads(json.dumps(event))
        altered['payload']['loading_block'] = '99'
        conflict = self.sync([altered])
        self.assertEqual(conflict.json()['results'][0]['status'], 'conflict')
        self.assertEqual(conflict.json()['results'][0]['code'], 'event_id_reused')
        self.assertEqual(OfflineFieldEventConflict.objects.count(), 1)
        self.assertEqual(Trip.objects.count(), 1)

        changed_claim = json.loads(json.dumps(event))
        changed_claim['actor_id'] = self.driver.id
        claim_conflict = self.sync([changed_claim])
        self.assertEqual(claim_conflict.json()['results'][0]['status'], 'conflict')
        self.assertEqual(claim_conflict.json()['results'][0]['code'], 'event_id_reused')
        self.assertEqual(OfflineFieldEventConflict.objects.count(), 2)

    def test_standard_load_reuses_known_trip_and_keeps_ambiguous_event_for_review(self):
        initial = self.load_event('guarded-initial', 1)
        initial['payload']['load_intent'] = 'standard'
        accepted = self.sync([initial]).json()['results'][0]
        self.assertEqual(accepted['status'], 'accepted', accepted)
        trip_id = accepted['server_ids']['trip_id']

        repeat = self.load_event('guarded-repeat', 2)
        repeat['payload'].update(load_intent='standard', expected_open_trip_id=trip_id)
        result = self.sync([repeat]).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['load_already_recorded'])
        self.assertEqual(result['server_ids']['trip_id'], trip_id)

        unseen = self.load_event('guarded-unseen', 3)
        unseen['payload']['load_intent'] = 'standard'
        result = self.sync([unseen]).json()['results'][0]
        self.assertEqual(result['code'], 'new_load_confirmation_required')
        self.assertEqual(OfflineFieldEvent.objects.get(event_id=unseen['event_id']).status,
                         OfflineFieldEventStatus.CONFLICT)
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(TripClientAction.objects.filter(action_type='truck_loaded').count(), 1)

    def test_standard_load_ignores_completed_legacy_trip_without_completion_time(self):
        initial = self.load_event('legacy-completed-load', 1)
        initial['payload']['load_intent'] = 'standard'
        accepted = self.sync([initial]).json()['results'][0]
        old_id = accepted['server_ids']['trip_id']
        Trip.objects.filter(pk=old_id).update(
            status=TripStatus.COMPLETED, completed_at=None,
            operationally_closed_at=None,
        )

        next_load = self.load_event('after-legacy-completed-load', 2)
        next_load['payload'].update(load_intent='standard', expected_open_trip_id='')
        result = self.sync([next_load]).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertNotEqual(result['server_ids']['trip_id'], old_id)
        old = Trip.objects.get(pk=old_id)
        self.assertEqual(old.status, TripStatus.COMPLETED)
        self.assertIsNone(old.completed_at)
        self.assertIsNone(old.superseded_by_id)

    def test_standard_load_preserves_conflict_before_known_historical_completion(self):
        initial = self.load_event('historical-open-load', 1)
        initial['payload']['load_intent'] = 'standard'
        accepted = self.sync([initial]).json()['results'][0]
        Trip.objects.filter(pk=accepted['server_ids']['trip_id']).update(
            status=TripStatus.COMPLETED, completed_at=timezone.now() + timedelta(minutes=1),
        )
        unseen = self.load_event('before-known-completion', 2)
        unseen['payload']['load_intent'] = 'standard'
        result = self.sync([unseen]).json()['results'][0]
        self.assertEqual(result['code'], 'new_load_confirmation_required')
        self.assertEqual(Trip.objects.count(), 1)

    def test_standard_load_ignores_uncontrolled_legacy_trip_without_closure_time(self):
        initial = self.load_event('legacy-uncontrolled-load', 1)
        initial['payload']['load_intent'] = 'standard'
        old_id = self.sync([initial]).json()['results'][0]['server_ids']['trip_id']
        Trip.objects.filter(pk=old_id).update(
            status=TripStatus.UNCONTROLLED, completed_at=None,
            operationally_closed_at=None,
        )
        event = self.load_event('new-load-on-another-device', 2)
        event['payload'].update(load_intent='standard', expected_open_trip_id='')
        first = self.sync([event], device_id='another-working-device').json()['results'][0]
        self.assertEqual(first['status'], 'accepted', first)
        repeated = self.sync([event], device_id='another-working-device').json()['results'][0]
        self.assertEqual(repeated['status'], 'deduplicated', repeated)
        self.assertEqual(first['server_ids']['trip_id'], repeated['server_ids']['trip_id'])
        self.assertEqual(Trip.objects.count(), 2)
        old = Trip.objects.get(pk=old_id)
        self.assertEqual(old.status, TripStatus.UNCONTROLLED)
        self.assertIsNone(old.operationally_closed_at)
        self.assertIsNone(old.superseded_by_id)

    def test_standard_load_preserves_conflict_before_known_operational_closure(self):
        initial = self.load_event('historical-operational-close', 1)
        initial['payload']['load_intent'] = 'standard'
        old_id = self.sync([initial]).json()['results'][0]['server_ids']['trip_id']
        Trip.objects.filter(pk=old_id).update(
            status=TripStatus.COMPLETED, completed_at=None,
            operationally_closed_at=timezone.now() + timedelta(minutes=1),
        )
        event = self.load_event('before-known-operational-close', 2)
        event['payload'].update(load_intent='standard', expected_open_trip_id='')
        result = self.sync([event]).json()['results'][0]
        self.assertEqual(result['status'], 'conflict', result)
        self.assertEqual(result['code'], 'new_load_confirmation_required')
        self.assertEqual(Trip.objects.count(), 1)

    def test_confirmed_offline_cycle_links_to_pending_load_and_keeps_device_time(self):
        opened_at = timezone.now() - timedelta(minutes=12)
        type(self.shift).objects.filter(pk=self.shift.pk).update(opened_at=opened_at)
        HaulAssignment.objects.filter(pk=self.assignment.pk).update(assigned_at=opened_at)
        initial = self.load_event('guarded-offline-first', 1, occurred_at=opened_at + timedelta(minutes=1))
        initial['payload']['load_intent'] = 'standard'
        next_at = opened_at + timedelta(minutes=8)
        second = self.load_event('guarded-offline-new', 2, occurred_at=next_at)
        second['depends_on'] = [initial['event_id']]
        second['payload'].update(load_intent='new_cycle', expected_open_trip_local_id=initial['local_trip_id'])
        results = self.sync([initial, second]).json()['results']
        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'], results)
        old, new = Trip.objects.order_by('id')
        self.assertEqual(old.superseded_by_id, new.pk)
        self.assertEqual(new.loaded_at, next_at)
        self.assertEqual(new.status, TripStatus.LOADED_WAITING_UNLOAD)

        stale = self.load_event('guarded-offline-stale', 3)
        stale['payload'].update(load_intent='new_cycle', expected_open_trip_id=old.pk)
        result = self.sync([stale]).json()['results'][0]
        self.assertEqual(result['code'], 'new_load_confirmation_outdated')
        self.assertEqual(Trip.objects.count(), 2)

    def test_partial_batch_and_dependency_local_trip_mapping(self):
        first = self.load_event('load-chain-1', 10)
        second = self.load_event('load-chain-2', 11)
        second['depends_on'] = [first['event_id']]
        second['payload']['expected_open_trip_local_id'] = first['local_trip_id']
        invalid = {'event_id': 'broken', 'event_type': 'excavator.trip.loaded', 'format_version': 1}

        response = self.sync([second, invalid, first])

        self.assertEqual(response.status_code, 200, response.content)
        results = response.json()['results']
        self.assertEqual([item['status'] for item in results], ['accepted', 'invalid', 'accepted'])
        trips = list(Trip.objects.order_by('id'))
        self.assertEqual(len(trips), 2)
        self.assertEqual(trips[0].status, TripStatus.UNCONTROLLED)
        self.assertEqual(trips[0].superseded_by_id, trips[1].id)
        self.assertEqual(trips[1].status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(results[0]['server_ids']['trip_id'], trips[1].id)
        self.assertEqual(OfflineFieldEvent.objects.count(), 2)
        self.assertEqual(
            OfflineFieldEventConflict.objects.filter(existing_event__isnull=True).count(),
            1,
        )

    def test_missing_dependency_is_retry_then_succeeds(self):
        event = self.load_event('load-after-missing', 2)
        event['depends_on'] = ['load-before-missing']
        event['payload']['expected_open_trip_local_id'] = 'local-load-before-missing'

        waiting = self.sync([event]).json()['results'][0]
        self.assertEqual(waiting['status'], 'retry')
        self.assertTrue(waiting['retryable'])
        self.assertEqual(Trip.objects.count(), 0)

        dependency = self.load_event('load-before-missing', 1)
        accepted = self.sync([dependency, event]).json()['results']
        self.assertEqual([item['status'] for item in accepted], ['accepted', 'accepted'])
        self.assertEqual(Trip.objects.count(), 2)

    def test_manual_load_return_then_new_load_keeps_one_trip_and_original_time(self):
        self._open_shift_two_hours_ago()
        start = timezone.now() - timedelta(minutes=4)
        self.truck_shift.closed_at = start - timedelta(minutes=1)
        self.truck_shift.save(update_fields=['closed_at'])
        first = self.load_event('first-load', 1, occurred_at=start)
        first['payload']['load_intent'] = 'standard'
        cancel = self._excavator_cancel_event(
            event_id='return-first', sequence=2, occurred_at=start + timedelta(seconds=15),
            local_trip_id=first['local_trip_id'], depends_on=[first['event_id']],
        )
        cancel['payload'].update(truck_id=self.truck.pk, source_load_event_id=first['event_id'])
        next_time = start + timedelta(minutes=1)
        second = self.load_event('next-load', 3, occurred_at=next_time)
        second.update(depends_on=[cancel['event_id']])
        second['payload'].update(load_intent='standard', expected_open_trip_id='')
        batch = [first, cancel, second]
        results = self.sync(batch).json()['results']
        self.assertEqual([item['status'] for item in results], ['accepted'] * 3, results)
        replay = self.sync(batch).json()['results']
        self.assertEqual([item['status'] for item in replay], ['deduplicated'] * 3)
        old, new = Trip.objects.order_by('loaded_at')
        self.assertEqual(old.status, TripStatus.CANCELLED)
        self.assertEqual(new.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(new.loaded_at, next_time)
        self.assertEqual(new.pk, replay[-1]['server_ids']['trip_id'])

    def test_controlled_load_does_not_get_a_manual_expiry(self):
        event = self.load_event('driver-in-shift', 1)
        event['payload'].update(manual_control=False, load_intent='standard')
        result = self.sync([event]).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertIsNotNone(Trip.objects.get().driver_control_shift_id)
        self.assertNotIn('manual_preview_expires_at', result)

    def test_loaded_event_can_be_cancelled_by_dependent_local_reference(self):
        loaded = self.load_event('load-to-cancel', 1)
        cancelled = {
            'event_id': 'cancel-local-load',
            'event_type': 'excavator.trip.loaded.cancelled',
            'format_version': 1,
            'occurred_at': (timezone.datetime.fromisoformat(loaded['occurred_at']) + timedelta(seconds=1)).isoformat(),
            'sequence': 2,
            'depends_on': [loaded['event_id']],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'local_trip_id': loaded['local_trip_id'],
            'payload': {'local_trip_id': loaded['local_trip_id']},
        }

        results = self.sync([cancelled, loaded]).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        trip = Trip.objects.get()
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        self.assertEqual(results[0]['server_ids']['trip_id'], trip.id)

    def _excavator_cancel_event(self, *, event_id, sequence, occurred_at, local_trip_id, depends_on=()):
        return {
            'event_id': event_id,
            'event_type': 'excavator.trip.loaded.cancelled',
            'format_version': 1,
            'occurred_at': occurred_at.isoformat(),
            'sequence': sequence,
            'depends_on': list(depends_on),
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'local_trip_id': local_trip_id,
            'payload': {'local_trip_id': local_trip_id},
        }

    def test_excavator_cancel_before_load_time_is_accepted(self):
        """Сервер не отклоняет отмену из-за времени раньше погрузки — принимает по времени нажатия."""
        self._open_shift_two_hours_ago()
        loaded = self.load_event('load-cancel-before-load', 1)
        loaded_at = timezone.datetime.fromisoformat(loaded['occurred_at'])
        loaded_result = self.sync([loaded]).json()['results'][0]
        self.assertEqual(loaded_result['status'], 'accepted', loaded_result)
        trip = Trip.objects.get(pk=loaded_result['server_ids']['trip_id'])

        cancelled = self._excavator_cancel_event(
            event_id='cancel-before-load-time', sequence=2,
            occurred_at=loaded_at - timedelta(seconds=5),
            local_trip_id=loaded['local_trip_id'],
            depends_on=[loaded['event_id']],
        )
        result = self.sync([cancelled]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        self.assertEqual(trip.cancelled_at, timezone.datetime.fromisoformat(cancelled['occurred_at']))

    def test_excavator_repeated_cancel_of_already_cancelled_trip_is_accepted(self):
        """Повторная отмена уже отменённого рейса — «уже записано», не конфликт."""
        loaded = self.load_event('load-repeat-cancel', 1)
        loaded_result = self.sync([loaded]).json()['results'][0]
        trip = Trip.objects.get(pk=loaded_result['server_ids']['trip_id'])
        loaded_at = timezone.datetime.fromisoformat(loaded['occurred_at'])

        first_cancel = self._excavator_cancel_event(
            event_id='cancel-repeat-first', sequence=2,
            occurred_at=loaded_at + timedelta(seconds=1),
            local_trip_id=loaded['local_trip_id'],
            depends_on=[loaded['event_id']],
        )
        first_result = self.sync([first_cancel]).json()['results'][0]
        self.assertEqual(first_result['status'], 'accepted', first_result)

        second_cancel = self._excavator_cancel_event(
            event_id='cancel-repeat-second', sequence=3,
            occurred_at=loaded_at + timedelta(seconds=2),
            local_trip_id=loaded['local_trip_id'],
            depends_on=[loaded['event_id']],
        )
        second_result = self.sync([second_cancel]).json()['results'][0]

        self.assertEqual(second_result['status'], 'accepted', second_result)
        self.assertEqual(second_result['server_ids']['trip_id'], trip.id)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.CANCELLED)

    def test_excavator_cannot_cancel_a_trip_already_unloaded(self):
        """Отмена уже разгруженного рейса остаётся отказом — это не время, а факт разгрузки."""
        loaded = self.load_event('load-completed-cancel', 1)
        loaded_at = timezone.datetime.fromisoformat(loaded['occurred_at'])
        loaded_result = self.sync([loaded]).json()['results'][0]
        trip = Trip.objects.get(pk=loaded_result['server_ids']['trip_id'])
        self.assertTrue(finalize_trip_unloaded(
            trip, driver=self.driver, unloading_shift=self.truck_shift,
            occurred_at=loaded_at + timedelta(minutes=10),
        ))

        cancelled = self._excavator_cancel_event(
            event_id='cancel-after-unload', sequence=2,
            occurred_at=loaded_at + timedelta(minutes=11),
            local_trip_id=loaded['local_trip_id'],
            depends_on=[loaded['event_id']],
        )
        result = self.sync([cancelled]).json()['results'][0]

        self.assertEqual(result['status'], 'conflict', result)
        self.assertEqual(result['code'], 'trip_not_cancellable')
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)

    def _open_shift_two_hours_ago(self):
        moment = timezone.now() - timedelta(hours=2)
        self.shift.opened_at = moment
        self.shift.save(update_fields=['opened_at'])
        self.truck_shift.opened_at = moment
        self.truck_shift.save(update_fields=['opened_at'])
        self.assignment.assigned_at = moment
        self.assignment.save(update_fields=['assigned_at'])
        return moment

    def _excavator_downtime_event(self, *, event_id, sequence, reason, occurred_at, **extra):
        event = {
            'event_id': event_id,
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': occurred_at.isoformat(),
            'sequence': sequence,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': reason.id},
        }
        event.update(extra)
        return event

    def _excavator_downtime_reason(self, name):
        return DowntimeReason.objects.create(
            name=name,
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )

    def test_lagging_clock_does_not_block_a_downtime_reason_switch(self):
        """Сервер не отклоняет работника из-за отставших часов.

        Машинист с отведёнными назад часами всё равно переключает причину —
        сервер принимает переключение и использует эффективное время (начало
        текущего простоя), а не заявленное более раннее время устройства, так
        что интервал не становится отрицательным.
        """
        self._open_shift_two_hours_ago()
        first = self._excavator_downtime_reason('Экскаватор: первая причина')
        second = self._excavator_downtime_reason('Экскаватор: вторая причина')
        first_started_at = timezone.now()
        started = self.sync([self._excavator_downtime_event(
            event_id='eo-downtime-a', sequence=1, reason=first, occurred_at=first_started_at,
        )]).json()['results'][0]
        self.assertEqual(started['status'], 'accepted', started)

        switch = self.sync([self._excavator_downtime_event(
            event_id='eo-downtime-b', sequence=2, reason=second,
            occurred_at=timezone.now() - timedelta(minutes=30),
        )]).json()['results'][0]

        self.assertEqual(switch['status'], 'accepted', switch)
        first_event = DowntimeEvent.objects.get(reason=first)
        second_event = DowntimeEvent.objects.get(reason=second)
        self.assertEqual(first_event.ended_at, first_started_at)
        self.assertEqual(second_event.started_at, first_started_at)
        self.assertIsNone(second_event.ended_at)

    def test_sent_live_unblocks_a_downtime_reason_switch(self):
        """Подмена времени идёт до проверок порядка, поэтому лечит блокировку.

        Тот же сценарий с подсказкой оболочки: переключение проходит, а обе
        записи простоя сходятся на времени расписки сервера — без разрыва.
        """
        self._open_shift_two_hours_ago()
        first = self._excavator_downtime_reason('Экскаватор: первая причина')
        second = self._excavator_downtime_reason('Экскаватор: вторая причина')
        self.sync([self._excavator_downtime_event(
            event_id='eo-live-a', sequence=1, reason=first, occurred_at=timezone.now(),
        )])

        switch = self.sync([self._excavator_downtime_event(
            event_id='eo-live-b', sequence=2, reason=second,
            occurred_at=timezone.now() - timedelta(minutes=30), sent_live=True,
        )]).json()['results'][0]

        self.assertEqual(switch['status'], 'accepted', switch)
        self.assertTrue(switch['device_clock_adjusted'])
        receipt = OfflineFieldEvent.objects.get(event_id='eo-live-b')
        opened = DowntimeEvent.objects.get(reason=second)
        closed = DowntimeEvent.objects.get(reason=first)
        self.assertEqual(opened.started_at, receipt.received_at)
        self.assertEqual(closed.ended_at, receipt.received_at)
        self.assertIsNone(opened.ended_at)

    def test_excavator_load_without_open_driver_shift_is_recorded_once(self):
        self._open_shift_two_hours_ago()
        now = timezone.now()
        self.truck_shift.closed_at = now - timedelta(minutes=2)
        self.truck_shift.save(update_fields=['closed_at'])
        event = self.load_event(occurred_at=now - timedelta(minutes=1))
        event['payload']['manual_control'] = False

        result = self.sync([event]).json()['results'][0]
        replay = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(replay['status'], 'deduplicated', replay)
        self.assertEqual(replay['server_ids']['trip_id'], result['server_ids']['trip_id'])
        trip = Trip.objects.get()
        self.assertEqual(trip.loading_shift_id, self.shift.id)
        self.assertEqual(trip.truck_id, self.truck.id)
        self.assertTrue(trip.driver_participation_recorded)
        self.assertIsNone(trip.driver_control_shift_id)
        from trips.manual_loading import manual_dump_card_expires_at
        deadline = manual_dump_card_expires_at(trip).isoformat()
        self.assertEqual(result['manual_preview_expires_at'], deadline)
        self.assertEqual(replay['manual_preview_expires_at'], deadline)
        self.assertIn('manual_preview_server_now', replay)
        self.truck_shift.refresh_from_db()
        self.assertIsNotNone(self.truck_shift.closed_at)

        from shifts.services import open_driver_shift_from_device

        loading_time = trip.loaded_at
        driver_shift, created, _ = open_driver_shift_from_device(
            employee=self.driver, equipment=self.truck, shift_type=self.truck_shift.shift_type,
            readings={
                'start_fuel': self.truck_shift.start_fuel,
                'start_mileage': self.truck_shift.start_mileage,
                'start_engine_hours': self.truck_shift.start_engine_hours,
            },
            client_action_id='driver-opens-after-excavator-load',
            opened_at=timezone.now(),
        )
        self.assertTrue(created)
        trip.refresh_from_db()
        self.assertEqual(trip.driver_control_shift_id, driver_shift.pk)
        self.assertEqual(trip.excavator_operator_id, self.operator.id)
        self.assertEqual(trip.loaded_at, loading_time)
        self.assertIsNone(trip.completed_at)
        client = self.driver_client()
        screen = client.get(reverse('driver_shift'))
        self.assertContains(screen, f'data-driver-active-trip-id="{trip.pk}"')

        unload = {
            'event_id': 'driver-unloads-inherited-trip',
            'event_type': 'driver.trip.unloaded',
            'format_version': 1,
            'occurred_at': (driver_shift.opened_at + timedelta(seconds=1)).isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': driver_shift.pk,
            'equipment_id': self.truck.pk,
            'trip_id': trip.pk,
            'payload': {'trip_id': trip.pk},
        }
        result = self.sync([unload], client=client, role_code='driver').json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        trip.refresh_from_db()
        self.assertEqual(trip.unloading_shift_id, driver_shift.pk)
        self.assertEqual(trip.excavator_operator_id, self.operator.id)
        self.assertEqual(trip.loaded_at, loading_time)

    def test_queued_excavator_load_can_arrive_after_driver_shift_opens(self):
        self._open_shift_two_hours_ago()
        self.truck_shift.opened_at = timezone.now()
        self.truck_shift.workplace_code = 'driver'
        self.truck_shift.save(update_fields=['opened_at', 'workplace_code'])
        loaded_at = self.truck_shift.opened_at - timedelta(minutes=1)
        event = self.load_event(occurred_at=loaded_at)
        event['payload']['manual_control'] = False

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get()
        self.assertEqual(trip.driver_control_shift_id, self.truck_shift.pk)
        self.assertEqual(trip.loaded_at, loaded_at)
        self.assertEqual(trip.loading_shift_id, self.shift.pk)

    def test_sent_live_event_is_applied_at_the_server_receipt(self):
        """Событие ушло сразу после нажатия — время сервера и есть настоящее.

        Отстающие часы телефона в пределах смены иначе проходят как есть и
        записывают погрузку задним числом.
        """
        self._open_shift_two_hours_ago()
        device_time = timezone.now() - timedelta(minutes=30)
        event = self.load_event(occurred_at=device_time)
        event['sent_live'] = True

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['device_clock_adjusted'])
        receipt = OfflineFieldEvent.objects.get()
        trip = Trip.objects.get()
        self.assertEqual(receipt.occurred_at, device_time)
        self.assertEqual(trip.loaded_at, receipt.received_at)
        self.assertEqual(trip.load_time_source, 'server_receipt')

    def test_clock_unreliable_hint_inside_payload_is_honoured(self):
        """Подсказка принимается и из payload, и с верхнего уровня события.

        Клиентскую часть пишет другая роль; жёсткая привязка к одному месту
        уже расходилась между параллельными ветками.
        """
        self._open_shift_two_hours_ago()
        device_time = timezone.now() - timedelta(minutes=30)
        event = self.load_event(occurred_at=device_time)
        event['payload'] = dict(event['payload'], clock_unreliable='true')

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['device_clock_adjusted'])
        receipt = OfflineFieldEvent.objects.get()
        self.assertEqual(receipt.occurred_at, device_time)
        self.assertEqual(Trip.objects.get().loaded_at, receipt.received_at)

    def test_offline_event_without_clock_hints_keeps_its_device_time(self):
        """Без подсказок поведение не меняется: очередь сохраняет хронологию.

        Отложенное офлайн-событие обязано остаться на своём времени, иначе
        накопленная за смену очередь схлопнется в момент восстановления связи.
        """
        self._open_shift_two_hours_ago()
        device_time = timezone.now() - timedelta(minutes=30)
        event = self.load_event(occurred_at=device_time)

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertNotIn('device_clock_adjusted', result)
        trip = Trip.objects.get()
        self.assertEqual(trip.loaded_at, device_time)
        self.assertEqual(trip.load_time_source, 'excavator_device')

    def test_excavator_clock_one_minute_behind_is_accepted_without_adjustment(self):
        ten_minutes_ago = timezone.now() - timedelta(minutes=10)
        self.shift.opened_at = ten_minutes_ago
        self.shift.save(update_fields=['opened_at'])
        self.truck_shift.opened_at = ten_minutes_ago
        self.truck_shift.save(update_fields=['opened_at'])
        self.assignment.assigned_at = ten_minutes_ago
        self.assignment.save(update_fields=['assigned_at'])
        device_occurred_at = timezone.now() - timedelta(minutes=1)
        event = self.load_event(occurred_at=device_occurred_at)

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertNotIn('device_clock_adjusted', result)
        receipt = OfflineFieldEvent.objects.get()
        trip = Trip.objects.get()
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(trip.loaded_at, device_occurred_at)
        self.assertEqual(trip.load_time_source, 'excavator_device')

    def test_excavator_clock_ahead_uses_server_time_without_blocking_work(self):
        device_occurred_at = timezone.now() + timedelta(minutes=6)
        event = self.load_event(occurred_at=device_occurred_at)
        result = self.sync([event]).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['device_clock_adjusted'])
        receipt = OfflineFieldEvent.objects.get()
        trip = Trip.objects.get()
        self.assertEqual(receipt.status, 'accepted')
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(trip.loaded_at, receipt.received_at)
        self.assertEqual(trip.load_received_at, receipt.received_at)
        self.assertEqual(trip.load_time_source, 'server_receipt')
        self.assertEqual(result['device_occurred_at'], device_occurred_at.isoformat())
        self.assertEqual(result['effective_occurred_at'], receipt.received_at.isoformat())

    def test_legacy_excavator_clock_conflict_replays_same_event_without_duplicate(self):
        received_at = timezone.now()
        device_occurred_at = received_at + timedelta(minutes=6)
        event = self.load_event(event_id='legacy-clock-load', occurred_at=device_occurred_at)
        normalized = normalize_offline_event(
            event,
            role_code='excavator_operator',
            device_id='device-test-001',
            received_at=received_at,
        )
        OfflineFieldEvent.objects.create(
            event_id=event['event_id'],
            event_type=event['event_type'],
            format_version=event['format_version'],
            actor=self.operator,
            access=self.access,
            role_code='excavator_operator',
            device_id='device-test-001',
            sequence=event['sequence'],
            depends_on=event['depends_on'],
            occurred_at=device_occurred_at,
            received_at=received_at,
            shift=self.shift,
            equipment=self.excavator,
            local_trip_id=event['local_trip_id'],
            context_snapshot=event['context_snapshot'],
            payload=event['payload'],
            fingerprint=normalized['fingerprint'],
            status='conflict',
            error_code='device_clock_ahead',
            error_message='Часы устройства заметно опережают сервер. Требуется сверка.',
        )

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertEqual(OfflineFieldEvent.objects.count(), 1)
        self.assertEqual(Trip.objects.count(), 1)
        receipt = OfflineFieldEvent.objects.get()
        self.assertEqual(receipt.status, 'accepted')
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(Trip.objects.get().loaded_at, received_at)

    def _store_legacy_conflicted_event(self, event, *, received_at, error_code, error_message):
        """Recreate a receipt saved by a shell that had no clock recovery."""
        normalized = normalize_offline_event(
            event,
            role_code='excavator_operator',
            device_id='device-test-001',
            received_at=received_at,
        )
        return OfflineFieldEvent.objects.create(
            event_id=event['event_id'],
            event_type=event['event_type'],
            format_version=event['format_version'],
            actor=self.operator,
            access=self.access,
            role_code='excavator_operator',
            device_id='device-test-001',
            sequence=event['sequence'],
            depends_on=event['depends_on'],
            occurred_at=timezone.datetime.fromisoformat(event['occurred_at']),
            received_at=received_at,
            shift=self.shift,
            equipment=self.excavator,
            local_trip_id=event.get('local_trip_id', ''),
            context_snapshot=event.get('context_snapshot', {}),
            payload=event['payload'],
            fingerprint=normalized['fingerprint'],
            status='conflict',
            error_code=error_code,
            error_message=error_message,
        )

    def _open_shift_context_earlier(self, delta):
        moment = timezone.now() - delta
        self.shift.opened_at = moment
        self.shift.save(update_fields=['opened_at'])
        self.truck_shift.opened_at = moment
        self.truck_shift.save(update_fields=['opened_at'])
        self.assignment.assigned_at = moment
        self.assignment.save(update_fields=['assigned_at'])
        return moment

    def test_dependency_chain_recovers_when_only_the_parent_clock_was_ahead(self):
        """The phone may resync its clock between two queued offline actions.

        The dependent event then carries an honest timestamp and is rejected
        only because its parent was held by ``device_clock_ahead``.  Такая
        цепочка обязана восстанавливаться целиком, иначе второе действие
        машиниста теряется навсегда.
        """
        self._open_shift_context_earlier(timedelta(minutes=30))
        received_at = timezone.now() - timedelta(minutes=2)
        loaded = self.load_event(
            'chain-load', 1, occurred_at=received_at + timedelta(minutes=40),
        )
        cancelled = {
            'event_id': 'chain-cancel',
            'event_type': 'excavator.trip.loaded.cancelled',
            'format_version': 1,
            'occurred_at': (received_at - timedelta(seconds=30)).isoformat(),
            'sequence': 2,
            'depends_on': [loaded['event_id']],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'local_trip_id': loaded['local_trip_id'],
            'payload': {'local_trip_id': loaded['local_trip_id']},
        }
        self._store_legacy_conflicted_event(
            loaded,
            received_at=received_at,
            error_code='device_clock_ahead',
            error_message='Часы устройства заметно опережают сервер. Требуется сверка.',
        )
        self._store_legacy_conflicted_event(
            cancelled,
            received_at=received_at,
            error_code='dependency_rejected',
            error_message='Предыдущее событие требует сверки или отклонено.',
        )

        results = self.sync([loaded, cancelled]).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'], results)
        self.assertEqual(OfflineFieldEvent.objects.count(), 2)
        trip = Trip.objects.get()
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        self.assertEqual(trip.loaded_at, received_at)
        self.assertEqual(trip.cancelled_at, received_at)

    def test_real_conflict_chain_is_not_reopened_by_clock_recovery(self):
        """Настоящий доменный конфликт родителя остаётся терминальным."""
        self._open_shift_context_earlier(timedelta(minutes=30))
        received_at = timezone.now() - timedelta(minutes=2)
        loaded = self.load_event(
            'real-conflict-load', 1, occurred_at=received_at - timedelta(seconds=5),
        )
        cancelled = {
            'event_id': 'real-conflict-cancel',
            'event_type': 'excavator.trip.loaded.cancelled',
            'format_version': 1,
            'occurred_at': (received_at - timedelta(seconds=1)).isoformat(),
            'sequence': 2,
            'depends_on': [loaded['event_id']],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'local_trip_id': loaded['local_trip_id'],
            'payload': {'local_trip_id': loaded['local_trip_id']},
        }
        self._store_legacy_conflicted_event(
            loaded,
            received_at=received_at,
            error_code='open_trip_changed',
            error_message='Незакрытый рейс самосвала уже изменился.',
        )
        self._store_legacy_conflicted_event(
            cancelled,
            received_at=received_at,
            error_code='dependency_rejected',
            error_message='Предыдущее событие требует сверки или отклонено.',
        )

        results = self.sync([loaded, cancelled]).json()['results']

        self.assertEqual([item['status'] for item in results], ['conflict', 'conflict'], results)
        self.assertEqual(results[0]['code'], 'open_trip_changed')
        self.assertEqual(results[1]['code'], 'dependency_rejected')
        self.assertEqual(Trip.objects.count(), 0)

    def test_excavator_wrong_timezone_behind_shift_start_uses_server_time(self):
        """Часовой пояс может увести время устройства и назад, не только вперёд.

        Действие, привязанное к смене, не может произойти раньше её открытия.
        Машинист обязан продолжать работу так же, как водитель.
        """
        self.shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Экскаватор: часовой пояс назад',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        device_occurred_at = timezone.now() - timedelta(hours=10)
        event = {
            'event_id': 'excavator-clock-timezone-behind',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': device_occurred_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': reason.id},
        }

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['device_clock_adjusted'])
        receipt = OfflineFieldEvent.objects.get(event_id=event['event_id'])
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(downtime.started_at, receipt.received_at)

    def test_excavator_event_before_shift_stays_a_conflict_when_receipt_is_outside(self):
        """Коррекция не превращается в универсальную отмену проверки смены."""
        self.shift.opened_at = timezone.now() + timedelta(minutes=30)
        self.shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Экскаватор: смена ещё не открыта',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        event = {
            'event_id': 'excavator-before-shift',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': timezone.now().isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': reason.id},
        }

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'conflict', result)
        self.assertEqual(result['code'], 'event_before_shift')
        self.assertFalse(DowntimeEvent.objects.filter(reason=reason).exists())

    def test_late_event_after_shift_close_is_accepted_into_its_own_shift_history(self):
        """Телефон — источник истины: связь подвела, событие честно опоздало,
        но реально случилось до того, как смена была открыта на сервере в
        этом окне. Раньше это был отказ (event_after_shift); теперь событие
        ложится в историю СВОЕЙ смены её собственным временем."""
        opened_at = timezone.now() - timedelta(hours=6)
        closed_at = timezone.now() - timedelta(hours=1)
        self.shift.opened_at = opened_at
        self.shift.closed_at = closed_at
        self.shift.save(update_fields=['opened_at', 'closed_at'])
        reason = DowntimeReason.objects.create(
            name='Простой, опоздавший после закрытия смены',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        device_occurred_at = closed_at + timedelta(minutes=5)
        event = {
            'event_id': 'excavator-after-shift',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': device_occurred_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': reason.id},
        }

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(downtime.equipment_id, self.excavator.id)
        self.assertEqual(downtime.started_at, device_occurred_at)

    def test_excavator_downtime_clock_ahead_uses_server_time(self):
        self.shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Простой при неверных часах',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        device_occurred_at = timezone.now() + timedelta(minutes=6)
        event = {
            'event_id': 'excavator-clock-downtime-start',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': device_occurred_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': reason.id},
        }

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        receipt = OfflineFieldEvent.objects.get()
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(downtime.started_at, receipt.received_at)
        self.assertTrue(result['device_clock_adjusted'])

    def test_driver_clock_ahead_no_longer_blocks_the_action(self):
        """A future driver clock is tolerated the same way an excavator's is.

        This case used to be rejected with ``device_clock_ahead``, which stopped
        a driver whose phone was manually set forward. The device value stays in
        the receipt for audit while the action runs on server receipt time.
        """
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Driver future clock',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        device_occurred_at = timezone.now() + timedelta(minutes=6)
        event = {
            'event_id': 'driver-clock-downtime-start',
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': device_occurred_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'reason_id': reason.id},
        }

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-clock-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['device_clock_adjusted'])
        self.assertEqual(result['time_source'], 'server_receipt')
        receipt = OfflineFieldEvent.objects.get(event_id=event['event_id'])
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(downtime.started_at, receipt.received_at)
        self.assertEqual(DowntimeEvent.objects.filter(reason=reason).count(), 1)

    def test_driver_unload_wait_is_accepted_even_if_server_sees_empty_truck(self):
        from downtimes.driver_workflow import driver_downtime_requires_loaded_trip

        reason, _ = DowntimeReason.objects.get_or_create(
            name='Ожидание разгрузки',
            defaults={'equipment_type': self.truck_type, 'show_for_truck_driver': True},
        )
        self.assertTrue(driver_downtime_requires_loaded_trip(reason))
        event = {
            'event_id': 'driver-unload-wait-empty-on-server',
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': timezone.now().isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'reason_id': reason.id},
        }

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-unload-wait-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(DowntimeEvent.objects.filter(reason=reason, ended_at__isnull=True).exists())

    def driver_downtime_event(self, *, event_id, sequence, reason, occurred_at, depends_on=()):
        return {
            'event_id': event_id,
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': occurred_at.isoformat(),
            'sequence': sequence,
            'depends_on': list(depends_on),
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'reason_id': reason.id},
        }

    def test_driver_clock_one_minute_behind_is_accepted_without_adjustment(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Driver clock one minute behind',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        device_occurred_at = timezone.now() - timedelta(minutes=1)
        event = self.driver_downtime_event(
            event_id='driver-clock-behind', sequence=1,
            reason=reason, occurred_at=device_occurred_at,
        )

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver',
            device_id='driver-clock-behind-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertNotIn('device_clock_adjusted', result)
        receipt = OfflineFieldEvent.objects.get(event_id=event['event_id'])
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(downtime.started_at, device_occurred_at)

    def test_driver_wrong_timezone_ahead_uses_server_time_and_is_idempotent(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Driver wrong timezone',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        device_occurred_at = timezone.now() + timedelta(hours=10)
        event = self.driver_downtime_event(
            event_id='driver-clock-timezone', sequence=1,
            reason=reason, occurred_at=device_occurred_at,
        )
        client = self.driver_client()

        first = self.sync(
            [event], client=client, role_code='driver', device_id='driver-clock-timezone-device',
        ).json()['results'][0]
        repeated = self.sync(
            [event], client=client, role_code='driver', device_id='driver-clock-timezone-device',
        ).json()['results'][0]

        self.assertEqual(first['status'], 'accepted', first)
        self.assertTrue(first['device_clock_adjusted'])
        self.assertEqual(first['time_source'], 'server_receipt')
        self.assertEqual(repeated['status'], 'deduplicated', repeated)
        receipt = OfflineFieldEvent.objects.get(event_id=event['event_id'])
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(downtime.started_at, receipt.received_at)
        self.assertEqual(first['device_occurred_at'], device_occurred_at.isoformat())
        self.assertEqual(first['effective_occurred_at'], receipt.received_at.isoformat())
        self.assertEqual(DowntimeEvent.objects.filter(reason=reason).count(), 1)

    def test_driver_wrong_timezone_behind_shift_start_uses_server_time(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Driver wrong timezone behind',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        device_occurred_at = timezone.now() - timedelta(hours=10)
        event = self.driver_downtime_event(
            event_id='driver-clock-timezone-behind', sequence=1,
            reason=reason, occurred_at=device_occurred_at,
        )

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver',
            device_id='driver-clock-timezone-behind-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['device_clock_adjusted'])
        self.assertEqual(result['time_source'], 'server_receipt')
        receipt = OfflineFieldEvent.objects.get(event_id=event['event_id'])
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(downtime.started_at, receipt.received_at)

    def test_legacy_driver_clock_conflict_and_dependent_chain_recover_in_order(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Driver legacy clock chain',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        received_at = timezone.now()
        device_started_at = received_at + timedelta(hours=8)
        # The phone clock was corrected before the dependent action. Its own
        # timestamp is valid; recovery must still follow the now-accepted
        # clock-conflict parent rather than leaving the chain terminal.
        device_ended_at = received_at + timedelta(seconds=30)
        started = self.driver_downtime_event(
            event_id='driver-legacy-clock-start', sequence=1,
            reason=reason, occurred_at=device_started_at,
        )
        ended = {
            'event_id': 'driver-legacy-clock-end',
            'event_type': 'driver.downtime.ended',
            'format_version': 1,
            'occurred_at': device_ended_at.isoformat(),
            'sequence': 2,
            'depends_on': [started['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'local_downtime_id': started['event_id'],
            'payload': {'local_downtime_id': started['event_id']},
        }
        for raw, code in ((started, 'device_clock_ahead'), (ended, 'dependency_rejected')):
            normalized = normalize_offline_event(
                raw, role_code='driver', device_id='driver-legacy-clock-device',
                received_at=received_at,
            )
            OfflineFieldEvent.objects.create(
                event_id=raw['event_id'], event_type=raw['event_type'],
                format_version=raw['format_version'], actor=self.driver,
                access=self.driver_access, role_code='driver',
                device_id='driver-legacy-clock-device', sequence=raw['sequence'],
                depends_on=raw['depends_on'], occurred_at=timezone.datetime.fromisoformat(raw['occurred_at']),
                received_at=received_at, shift=self.truck_shift, equipment=self.truck,
                local_downtime_id=normalized['local_downtime_id'],
                context_snapshot=normalized['context_snapshot'], payload=normalized['payload'],
                fingerprint=normalized['fingerprint'], status='conflict', error_code=code,
                error_message='legacy clock conflict',
            )

        results = self.sync(
            [ended, started], client=self.driver_client(), role_code='driver',
            device_id='driver-legacy-clock-device',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        interval = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(interval.started_at, received_at)
        self.assertEqual(interval.ended_at, device_ended_at)
        self.assertEqual(OfflineFieldEvent.objects.filter(status='accepted').count(), 2)
        repeated = self.sync(
            [ended, started], client=self.driver_client(), role_code='driver',
            device_id='driver-legacy-clock-device',
        ).json()['results']
        self.assertEqual([item['status'] for item in repeated], ['deduplicated', 'deduplicated'])
        self.assertEqual(DowntimeEvent.objects.filter(reason=reason).count(), 1)

    def test_driver_clock_adjustment_does_not_hide_real_context_conflict(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Driver real conflict',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        event = self.driver_downtime_event(
            event_id='driver-clock-real-conflict', sequence=1, reason=reason,
            occurred_at=timezone.now() + timedelta(hours=9),
        )
        event['equipment_id'] = self.excavator.id

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver',
            device_id='driver-clock-real-conflict-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'conflict')
        self.assertEqual(result['code'], 'equipment_context_changed')
        self.assertFalse(DowntimeEvent.objects.filter(reason=reason).exists())

    def test_driver_unload_clock_ahead_uses_server_operational_time(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        loaded_at = timezone.now() - timedelta(minutes=2)
        trip = Trip.objects.create(
            excavator=self.excavator, truck=self.truck,
            excavator_operator=self.operator, loading_shift=self.shift,
            rock_type=self.rock, dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=loaded_at,
        )
        device_occurred_at = timezone.now() + timedelta(minutes=6)
        event = {
            'event_id': 'driver-clock-unload',
            'event_type': 'driver.trip.unloaded',
            'format_version': 1,
            'occurred_at': device_occurred_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {'trip_id': trip.id},
        }

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver',
            device_id='driver-clock-unload-device',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        trip.refresh_from_db()
        receipt = OfflineFieldEvent.objects.get(event_id=event['event_id'])
        self.assertEqual(receipt.occurred_at, device_occurred_at)
        self.assertEqual(trip.completed_at, receipt.received_at)
        self.assertEqual(trip.unload_received_at, receipt.received_at)
        self.assertEqual(trip.unload_time_source, 'server_receipt')

    def test_historical_assignment_is_used_and_event_after_end_is_still_accepted(self):
        """Машинист — истина по погрузке даже если назначение уже формально истекло.

        Пока другой экскаватор ещё не принял самосвал (по времени) — сервер
        берёт последнее известное назначение этой пары техники, расхождение
        только в лог. Как только другой экскаватор его уже принял на момент
        нажатия — это уже реальное «чужой самосвал», и погрузка идёт через
        свободный ковш (решение пользователя 2026-09-26), не через назначение.
        """
        from trips.free_bucket import canonical_free_bucket_work_context_snapshot

        occurred_at = timezone.now()
        ended_at = occurred_at + timedelta(seconds=2)
        HaulAssignment.objects.filter(pk=self.assignment.id).update(
            status=AssignmentStatus.CANCELLED,
            ended_at=ended_at,
        )
        other_assignment = HaulAssignment.objects.create(
            truck=self.truck,
            excavator=self.other_excavator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=ended_at,
        )
        # assigned_at is auto_now_add — .create() cannot backdate it, so set it explicitly.
        HaulAssignment.objects.filter(pk=other_assignment.pk).update(assigned_at=ended_at)
        other_assignment.refresh_from_db()
        placement, _ = ExcavatorPlacement.objects.update_or_create(
            excavator=self.excavator,
            defaults={
                'zone': ExcavatorPlacement.Zone.ACTIVE,
                'work_rock_type': self.rock,
                'work_dump_point': self.dump_point,
                'changed_by': self.operator,
            },
        )
        ExcavatorDumpPointSetting.objects.update_or_create(
            placement=placement, dump_point=self.dump_point,
            defaults={'position': 1, 'changed_by': self.operator},
        )
        self.assertTrue(canonical_free_bucket_work_context_snapshot(self.excavator))

        historical = self.load_event('historical-load', 1, occurred_at=occurred_at)
        accepted = self.sync([historical]).json()['results'][0]
        self.assertEqual(accepted['status'], 'accepted', accepted)
        first_trip = Trip.objects.get()
        self.assertEqual(first_trip.excavator_id, self.excavator.id)
        self.assertTrue(finalize_trip_unloaded(
            first_trip, driver=self.driver, unloading_shift=self.truck_shift,
            occurred_at=ended_at + timedelta(milliseconds=500),
        ))

        too_late = self.load_event('late-load', 2, occurred_at=ended_at + timedelta(seconds=1))
        result = self.sync([too_late]).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        second_trip = Trip.objects.get(pk=result['server_ids']['trip_id'])
        self.assertEqual(second_trip.excavator_id, self.excavator.id)
        acceptance = FreeBucketAcceptance.objects.get(pk=result['server_ids']['free_bucket_acceptance_id'])
        self.assertEqual(acceptance.used_trip_id, second_trip.id)
        self.assertEqual(acceptance.primary_assignment_id, other_assignment.id)
        other_assignment.refresh_from_db()
        self.assertIsNone(other_assignment.ended_at)

    def test_load_accepted_when_no_assignment_ever_existed_for_the_pair(self):
        """Для пары техники вообще нет ни одного назначения — сервер всё равно не отклоняет.

        Погрузка машиниста принимается с той парой самосвал/экскаватор, что
        прислал телефон; недостающее назначение заводится по факту.
        """
        HaulAssignment.objects.filter(truck=self.truck, excavator=self.excavator).delete()

        event = self.load_event('load-with-no-assignment-ever', 1)
        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get(pk=result['server_ids']['trip_id'])
        self.assertEqual(trip.excavator_id, self.excavator.id)
        self.assertEqual(trip.truck_id, self.truck.id)
        self.assertTrue(
            HaulAssignment.objects.filter(truck=self.truck, excavator=self.excavator).exists()
        )

    def test_incoming_assignment_load_does_not_fall_back_to_free_bucket(self):
        from assignments.services import schedule_haul_assignment

        self.assignment.excavator = self.other_excavator
        self.assignment.save(update_fields=['excavator'])
        incoming, created = schedule_haul_assignment(truck=self.truck, excavator=self.excavator)
        self.assertTrue(created)
        self.assertEqual(incoming.status, AssignmentStatus.PENDING)
        event = self.load_event('load-during-incoming-transfer', 1)
        event['payload']['assignment_id'] = incoming.id

        result = self.sync([event]).json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get(pk=result['server_ids']['trip_id'])
        self.assertEqual(trip.excavator_id, self.excavator.id)
        self.assertEqual(trip.truck_id, self.truck.id)
        self.assertFalse(FreeBucketAcceptance.objects.filter(truck=self.truck).exists())

    def test_load_of_truck_openly_assigned_elsewhere_goes_through_free_bucket(self):
        """Самосвал открыто числится за ДРУГИМ экскаватором — грузим через свободный ковш.

        Решение пользователя 2026-09-26: не отказ, не второе назначение (это
        и уронило бы уникальный индекс на truck), и не переезд на пульте —
        основное назначение остаётся за другим экскаватором, рейс идёт через
        уже существующую механику FreeBucketAcceptance.
        """
        from trips.free_bucket import canonical_free_bucket_work_context_snapshot

        HaulAssignment.objects.filter(truck=self.truck, excavator=self.excavator).delete()
        other_assignment = HaulAssignment.objects.create(
            truck=self.truck, excavator=self.other_excavator,
            action=HaulAssignmentAction.ASSIGN, status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now() - timedelta(minutes=5),
        )
        placement, _ = ExcavatorPlacement.objects.update_or_create(
            excavator=self.excavator,
            defaults={
                'zone': ExcavatorPlacement.Zone.ACTIVE,
                'work_rock_type': self.rock,
                'work_dump_point': self.dump_point,
                'changed_by': self.operator,
            },
        )
        ExcavatorDumpPointSetting.objects.update_or_create(
            placement=placement, dump_point=self.dump_point,
            defaults={'position': 1, 'changed_by': self.operator},
        )
        self.assertTrue(canonical_free_bucket_work_context_snapshot(self.excavator))

        event = self.load_event('load-truck-claimed-by-other-excavator', 1)
        response = self.sync([event])

        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get(pk=result['server_ids']['trip_id'])
        self.assertEqual(trip.excavator_id, self.excavator.id)
        self.assertEqual(trip.truck_id, self.truck.id)
        acceptance = FreeBucketAcceptance.objects.get(pk=result['server_ids']['free_bucket_acceptance_id'])
        self.assertEqual(acceptance.status, FreeBucketAcceptanceStatus.USED)
        self.assertEqual(acceptance.used_trip_id, trip.id)
        self.assertEqual(acceptance.primary_assignment_id, other_assignment.id)
        other_assignment.refresh_from_db()
        self.assertIsNone(other_assignment.ended_at)
        self.assertEqual(other_assignment.status, AssignmentStatus.ACCEPTED)

    def test_delayed_load_keeps_driver_shift_from_occurrence_not_new_shift(self):
        occurred_at = timezone.now()
        self.truck_shift.opened_at = occurred_at - timedelta(minutes=10)
        self.truck_shift.closed_at = occurred_at + timedelta(seconds=1)
        self.truck_shift.save(update_fields=['opened_at', 'closed_at'])
        _new_driver, _new_access, new_shift = self.create_registered_driver_shift(
            self.truck,
            full_name='Новый водитель',
            access_code='200022',
        )
        new_shift.opened_at = self.truck_shift.closed_at + timedelta(seconds=1)
        new_shift.save(update_fields=['opened_at'])
        event = self.load_event('load-before-driver-change', 1, occurred_at=occurred_at)
        event['payload']['manual_control'] = False

        result = self.sync([event]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        trip = Trip.objects.get()
        self.assertEqual(trip.driver_control_shift_id, self.truck_shift.id)
        self.assertNotEqual(trip.driver_control_shift_id, new_shift.id)

    def test_late_unload_completes_original_not_new_trip(self):
        loaded_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.opened_at = loaded_at - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        old = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.UNCONTROLLED,
            loaded_at=loaded_at,
            load_received_at=loaded_at,
            load_time_source='server_receipt',
            operationally_closed_at=loaded_at + timedelta(minutes=5),
        )
        new = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        occurred_at = loaded_at + timedelta(minutes=4)
        event = {
            'event_id': 'driver-unload-old',
            'event_type': 'driver.trip.unloaded',
            'format_version': 1,
            'occurred_at': occurred_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': old.id,
            'payload': {'trip_id': old.id},
        }

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device-001',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertEqual(old.status, TripStatus.COMPLETED)
        self.assertEqual(old.completed_at, occurred_at)
        self.assertEqual(new.status, TripStatus.LOADED_WAITING_UNLOAD)

    def test_legacy_unload_action_is_imported_without_second_mutation(self):
        loaded_at = timezone.now() - timedelta(minutes=5)
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=loaded_at,
        )
        occurred_at = timezone.now() - timedelta(minutes=1)
        finalize_trip_unloaded(
            trip,
            driver=self.driver,
            unloading_shift=self.truck_shift,
            occurred_at=occurred_at,
        )
        TripClientAction.objects.create(
            action_type='trip_unloaded',
            client_action_id='legacy.unload:42',
            trip=trip,
            actor=self.driver,
        )
        event = {
            'event_id': 'legacy.unload:42',
            'event_type': 'driver.trip.unloaded',
            'format_version': 1,
            'occurred_at': occurred_at.isoformat(),
            'sequence': 42,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {'trip_id': trip.id},
        }

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device-legacy',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['legacy_action_imported'])
        self.assertEqual(TripClientAction.objects.filter(action_type='trip_unloaded').count(), 1)
        self.assertEqual(OfflineFieldEvent.objects.get().trip_id, trip.id)

    def test_dump_point_a_to_b_to_a_keeps_distinct_ordered_events(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        point_b = DumpPoint.objects.create(name='Склад Б')
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=timezone.now() - timedelta(minutes=2),
        )

        def changed(event_id, sequence, point_id, expected_point_id, depends_on=()):
            return {
                'event_id': event_id,
                'event_type': 'driver.trip.dump_point_changed',
                'format_version': 1,
                'occurred_at': (timezone.now() + timedelta(seconds=sequence)).isoformat(),
                'sequence': sequence,
                'depends_on': list(depends_on),
                'shift_id': self.truck_shift.id,
                'equipment_id': self.truck.id,
                'trip_id': trip.id,
                'payload': {
                    'trip_id': trip.id,
                    'dump_point_id': point_id,
                    'expected_actual_dump_point_id': expected_point_id,
                },
            }

        to_b = changed('dump-a-to-b', 1, point_b.id, self.dump_point.id)
        back_to_a = changed(
            'dump-b-to-a', 2, self.dump_point.id, point_b.id, [to_b['event_id']],
        )
        client = self.driver_client()

        result = self.sync(
            [back_to_a, to_b], client=client, role_code='driver', device_id='driver-device-dump',
        ).json()['results']

        self.assertEqual([item['status'] for item in result], ['accepted', 'accepted'])
        trip.refresh_from_db()
        self.assertEqual(trip.assigned_dump_point_id, self.dump_point.id)
        self.assertEqual(trip.actual_dump_point_id, self.dump_point.id)
        self.assertEqual(trip.dump_point_id, self.dump_point.id)
        repeated = self.sync(
            [to_b, back_to_a], client=client, role_code='driver', device_id='driver-device-dump',
        ).json()['results']
        self.assertEqual([item['status'] for item in repeated], ['deduplicated', 'deduplicated'])
        self.assertEqual(TripClientAction.objects.filter(action_type='change_actual_unload_point').count(), 2)

    def test_dump_point_current_choice_is_accepted_without_business_change(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=timezone.now() - timedelta(minutes=2),
        )
        event = {
            'event_id': 'dump-current-noop',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': timezone.now().isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': self.dump_point.id,
                'expected_actual_dump_point_id': self.dump_point.id,
            },
        }

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device-noop',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.assertTrue(result['no_change'])
        self.assertEqual(TripClientAction.objects.filter(action_type='change_actual_unload_point').count(), 0)
        trip.refresh_from_db()
        self.assertIsNone(trip.actual_dump_point_id)
        self.assertEqual(trip.dump_point_id, self.dump_point.id)

    def test_dump_point_change_rejects_inactive_reference(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        inactive = DumpPoint.objects.create(name='Закрытая точка offline', is_active=False)
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=timezone.now() - timedelta(minutes=2),
        )
        event = {
            'event_id': 'dump-inactive-point',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': timezone.now().isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': inactive.id,
                'expected_actual_dump_point_id': self.dump_point.id,
            },
        }

        result = self.sync(
            [event], client=self.driver_client(), role_code='driver', device_id='driver-device-inactive',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'conflict', result)
        self.assertEqual(result['code'], 'dump_point_changed')
        trip.refresh_from_db()
        self.assertEqual(trip.dump_point_id, self.dump_point.id)
        self.assertEqual(TripClientAction.objects.filter(action_type='change_actual_unload_point').count(), 0)

    def test_dump_point_change_and_dependent_unload_complete_same_exact_trip(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        changed_point = DumpPoint.objects.create(name='Склад offline')
        loaded_at = timezone.now() - timedelta(minutes=2)
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=loaded_at,
        )
        changed_at = loaded_at + timedelta(minutes=1)
        point_event = {
            'event_id': 'dump-before-unload',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': changed_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': changed_point.id,
                'expected_actual_dump_point_id': self.dump_point.id,
            },
        }
        unload_event = {
            'event_id': 'unload-after-dump-change',
            'event_type': 'driver.trip.unloaded',
            'format_version': 1,
            'occurred_at': (changed_at + timedelta(seconds=1)).isoformat(),
            'sequence': 2,
            'depends_on': [point_event['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {'trip_id': trip.id},
        }

        results = self.sync(
            [unload_event, point_event],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-device-change-unload',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.assigned_dump_point_id, self.dump_point.id)
        self.assertEqual(trip.actual_dump_point_id, changed_point.id)
        self.assertEqual(trip.dump_point_id, changed_point.id)
        self.assertEqual(Trip.objects.count(), 1)

    def test_late_equal_timestamp_dump_point_change_cannot_roll_back_newer_state(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        point_b = DumpPoint.objects.create(name='Склад равного времени Б')
        event_time = timezone.now() - timedelta(minutes=1)
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=event_time - timedelta(minutes=1),
        )

        first = {
            'event_id': 'dump-equal-time-first',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': event_time.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': point_b.id,
                'expected_actual_dump_point_id': self.dump_point.id,
            },
        }
        late_rollback = {
            'event_id': 'dump-equal-time-late',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': event_time.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': self.dump_point.id,
                'expected_actual_dump_point_id': point_b.id,
            },
        }

        first_result = self.sync(
            [first], client=self.driver_client(), role_code='driver', device_id='driver-device-equal-a',
        ).json()['results'][0]
        late_result = self.sync(
            [late_rollback], client=self.driver_client(), role_code='driver', device_id='driver-device-equal-b',
        ).json()['results'][0]

        self.assertEqual(first_result['status'], 'accepted', first_result)
        self.assertEqual(late_result['status'], 'conflict', late_result)
        self.assertEqual(late_result['code'], 'stale_dump_point_change')
        trip.refresh_from_db()
        self.assertEqual(trip.actual_dump_point_id, point_b.id)
        self.assertEqual(trip.dump_point_id, point_b.id)

    def test_equal_timestamp_dependent_point_changes_keep_device_order(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        point_b = DumpPoint.objects.create(name='Склад одной миллисекунды Б')
        point_c = DumpPoint.objects.create(name='Склад одной миллисекунды В')
        event_time = timezone.now() - timedelta(minutes=1)
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=self.shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            driver_participation_recorded=True,
            driver_control_shift=self.truck_shift,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loaded_at=event_time - timedelta(minutes=1),
        )

        first = {
            'event_id': 'dump-equal-dependent-first',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': event_time.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': point_b.id,
                'expected_actual_dump_point_id': self.dump_point.id,
            },
        }
        second = {
            'event_id': 'dump-equal-dependent-second',
            'event_type': 'driver.trip.dump_point_changed',
            'format_version': 1,
            'occurred_at': event_time.isoformat(),
            'sequence': 2,
            'depends_on': [first['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'trip_id': trip.id,
            'payload': {
                'trip_id': trip.id,
                'dump_point_id': point_c.id,
                'expected_actual_dump_point_id': point_b.id,
            },
        }

        results = self.sync(
            [second, first],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-device-equal-chain',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        trip.refresh_from_db()
        self.assertEqual(trip.actual_dump_point_id, point_c.id)
        self.assertEqual(trip.dump_point_id, point_c.id)

    def test_downtime_local_reference_maps_to_server_id(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Проверка offline простоя',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        started_at = timezone.now() - timedelta(minutes=2)
        ended_at = timezone.now() - timedelta(minutes=1)
        started = {
            'event_id': 'driver-downtime-start',
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': started_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'local_downtime_id': 'driver-downtime-local-1',
            'payload': {'reason_id': reason.id},
        }
        ended = {
            'event_id': 'driver-downtime-end',
            'event_type': 'driver.downtime.ended',
            'format_version': 1,
            'occurred_at': ended_at.isoformat(),
            'sequence': 2,
            'depends_on': [started['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'local_downtime_id': 'driver-downtime-local-1'},
        }

        results = self.sync(
            [ended, started],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-device-down',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        event = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(event.started_at, started_at)
        self.assertEqual(event.ended_at, ended_at)
        self.assertEqual(results[0]['server_ids']['downtime_event_id'], event.id)
        self.assertEqual(results[1]['server_ids']['downtime_event_id'], event.id)

    def test_driver_downtime_reason_switch_preserves_separate_intervals_and_total(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        first_reason = DowntimeReason.objects.create(
            name='Offline первая причина',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        second_reason = DowntimeReason.objects.create(
            name='Offline вторая причина',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        first_at = timezone.now() - timedelta(minutes=3)
        switched_at = first_at + timedelta(seconds=40)
        repeated_at = switched_at + timedelta(seconds=15)
        first = {
            'event_id': 'driver-downtime-switch-first',
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': first_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'reason_id': first_reason.id},
        }
        second = {
            'event_id': 'driver-downtime-switch-second',
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': switched_at.isoformat(),
            'sequence': 2,
            'depends_on': [first['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'reason_id': second_reason.id},
        }
        repeated = {
            'event_id': 'driver-downtime-switch-second-repeat',
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': repeated_at.isoformat(),
            'sequence': 3,
            'depends_on': [second['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'reason_id': second_reason.id},
        }

        results = self.sync(
            [repeated, second, first],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-device-downtime-switch',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted', 'accepted'])
        intervals = list(DowntimeEvent.objects.filter(equipment=self.truck).order_by('started_at', 'id'))
        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[0].reason, first_reason)
        self.assertEqual(intervals[0].started_at, first_at)
        self.assertEqual(intervals[0].ended_at, switched_at)
        self.assertEqual(intervals[1].reason, second_reason)
        self.assertEqual(intervals[1].started_at, switched_at)
        self.assertIsNone(intervals[1].ended_at)
        by_id = {item['event_id']: item for item in results}
        self.assertEqual(
            by_id[repeated['event_id']]['server_ids']['downtime_event_id'],
            intervals[1].id,
        )

    def test_downtime_start_event_id_is_backward_compatible_local_reference(self):
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Проверка совместимости offline простоя',
            equipment_type=self.truck_type,
            show_for_truck_driver=True,
        )
        started_at = timezone.now() - timedelta(minutes=2)
        ended_at = timezone.now() - timedelta(minutes=1)
        started = {
            'event_id': 'driver-downtime-start-fallback',
            'event_type': 'driver.downtime.started',
            'format_version': 1,
            'occurred_at': started_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {'reason_id': reason.id},
        }
        ended = {
            'event_id': 'driver-downtime-end-fallback',
            'event_type': 'driver.downtime.ended',
            'format_version': 1,
            'occurred_at': ended_at.isoformat(),
            'sequence': 2,
            'depends_on': [started['event_id']],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'local_downtime_id': started['event_id'],
            'payload': {},
        }

        results = self.sync(
            [ended, started],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-device-down-fallback',
        ).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        source = OfflineFieldEvent.objects.get(event_id=started['event_id'])
        event = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(source.local_downtime_id, started['event_id'])
        self.assertEqual(event.started_at, started_at)
        self.assertEqual(event.ended_at, ended_at)

    def test_legacy_excavator_downtime_end_accepts_numeric_active_reference(self):
        self.shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Legacy numeric offline downtime',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        started_at = timezone.now() - timedelta(minutes=2)
        ended_at = timezone.now() - timedelta(minutes=1)
        downtime = DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=reason,
            started_at=started_at,
        )
        ended = {
            'event_id': 'excavator-downtime-end-legacy-server-id',
            'event_type': 'excavator.downtime.ended',
            'format_version': 1,
            'occurred_at': ended_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'active_downtime_id': str(downtime.id)},
        }

        result = self.sync([ended]).json()['results'][0]

        self.assertEqual(result['status'], 'accepted')
        downtime.refresh_from_db()
        self.assertEqual(downtime.ended_at, ended_at)

    def test_excavator_offline_downtime_switch_uses_the_same_interval_contract(self):
        self.shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.shift.save(update_fields=['opened_at'])
        first_reason = DowntimeReason.objects.create(
            name='Экскаватор offline причина 1',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        second_reason = DowntimeReason.objects.create(
            name='Экскаватор offline причина 2',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        first_at = timezone.now() - timedelta(minutes=2)
        switched_at = first_at + timedelta(seconds=25)
        first = {
            'event_id': 'excavator-downtime-switch-first',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': first_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': first_reason.id},
        }
        second = {
            'event_id': 'excavator-downtime-switch-second',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': switched_at.isoformat(),
            'sequence': 2,
            'depends_on': [first['event_id']],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': second_reason.id},
        }

        results = self.sync([second, first]).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        intervals = list(DowntimeEvent.objects.filter(equipment=self.excavator).order_by('started_at', 'id'))
        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[0].reason, first_reason)
        self.assertEqual(intervals[0].ended_at, switched_at)
        self.assertEqual(intervals[1].reason, second_reason)
        self.assertEqual(intervals[1].started_at, switched_at)
        self.assertIsNone(intervals[1].ended_at)

    def test_legacy_excavator_downtime_end_accepts_local_active_reference(self):
        self.shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Legacy local offline downtime',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        started_at = timezone.now() - timedelta(minutes=2)
        ended_at = timezone.now() - timedelta(minutes=1)
        started = {
            'event_id': 'excavator-downtime-start-legacy-local',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': started_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'reason_id': reason.id},
        }
        ended = {
            'event_id': 'excavator-downtime-end-legacy-local',
            'event_type': 'excavator.downtime.ended',
            'format_version': 1,
            'occurred_at': ended_at.isoformat(),
            'sequence': 2,
            'depends_on': [started['event_id']],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'payload': {'active_downtime_id': started['event_id']},
        }

        results = self.sync([ended, started]).json()['results']

        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'])
        downtime = DowntimeEvent.objects.get(reason=reason)
        self.assertEqual(downtime.started_at, started_at)
        self.assertEqual(downtime.ended_at, ended_at)

    def test_auth_and_envelope_errors_are_classified(self):
        anonymous = Client().post(
            self.url,
            data=json.dumps({'format_version': 1, 'events': []}),
            content_type='application/json',
        )
        self.assertEqual(anonymous.status_code, 401)
        self.assertEqual(anonymous.json()['status'], 'auth_required')

        invalid = self.client.post(
            self.url,
            data='{',
            content_type='application/json',
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json()['status'], 'invalid')

    def test_legacy_driver_shift_close_preserves_occurred_at(self):
        self.truck_model.fuel_capacity_limit_l = 500
        self.truck_model.save(update_fields=['fuel_capacity_limit_l'])
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.start_fuel = 100
        self.truck_shift.start_mileage = 1000
        self.truck_shift.start_engine_hours = 100
        self.truck_shift.save(update_fields=[
            'opened_at', 'start_fuel', 'start_mileage', 'start_engine_hours',
        ])
        occurred_at = timezone.now() - timedelta(seconds=30)

        response = self.driver_client().post(
            reverse('driver_close_shift'),
            data={
                'shift_id': self.truck_shift.id,
                'client_action_id': 'legacy-driver-close-occurred',
                'end_fuel': '90',
                'end_mileage': '1010',
                'end_engine_hours': '101',
                'occurred_at': occurred_at.isoformat(),
            },
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.truck_shift.refresh_from_db()
        self.assertEqual(self.truck_shift.closed_at, occurred_at)
        action = self.truck_shift.client_actions.get(
            action_type='driver_shift_closed',
            client_action_id='legacy-driver-close-occurred',
        )
        self.assertGreater(action.created_at, self.truck_shift.closed_at)

    def test_offline_driver_shift_close_preserves_occurrence_and_receipt(self):
        self.truck_model.fuel_capacity_limit_l = 500
        self.truck_model.save(update_fields=['fuel_capacity_limit_l'])
        self.truck_shift.opened_at = timezone.now() - timedelta(minutes=10)
        self.truck_shift.start_fuel = 100
        self.truck_shift.start_mileage = 1000
        self.truck_shift.start_engine_hours = 100
        self.truck_shift.save(update_fields=[
            'opened_at', 'start_fuel', 'start_mileage', 'start_engine_hours',
        ])
        occurred_at = timezone.now() - timedelta(seconds=30)
        event = {
            'event_id': 'offline-driver-close',
            'event_type': 'driver.shift.closed',
            'format_version': 1,
            'occurred_at': occurred_at.isoformat(),
            'sequence': 1,
            'depends_on': [],
            'shift_id': self.truck_shift.id,
            'equipment_id': self.truck.id,
            'payload': {
                'end_fuel': '90',
                'end_mileage': '1010',
                'end_engine_hours': '101',
            },
        }

        result = self.sync(
            [event],
            client=self.driver_client(),
            role_code='driver',
            device_id='driver-device-close',
        ).json()['results'][0]

        self.assertEqual(result['status'], 'accepted', result)
        self.truck_shift.refresh_from_db()
        receipt = OfflineFieldEvent.objects.get(event_id=event['event_id'])
        self.assertEqual(self.truck_shift.closed_at, occurred_at)
        self.assertEqual(receipt.occurred_at, occurred_at)
        self.assertGreater(receipt.received_at, receipt.occurred_at)


@override_settings(EXCAVATOR_MANUAL_LOADING_ENABLED=True)
class OfflineEventPostgreSQLConcurrencyTests(TransactionTestCase):
    """Real row/advisory-lock tests; skipped by design on SQLite."""

    reset_sequences = True
    create_registered_driver_shift = (
        trip_fixtures.ExcavatorWorkServerIntegrationTests.create_registered_driver_shift
    )
    load_event = OfflineEventSyncTests.load_event
    _removed_cooldown_cancel_event = OfflineEventSyncTests._removed_cooldown_cancel_event
    _removed_cooldown_chain_fixture = OfflineEventSyncTests._removed_cooldown_chain_fixture
    _store_legacy_conflicted_event = OfflineEventSyncTests._store_legacy_conflicted_event

    def setUp(self):
        if connection.vendor != 'postgresql':
            self.skipTest('Тест конкурентности требует отдельную PostgreSQL-БД.')
        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(no_style(), apps.get_models()):
                cursor.execute(sql)
        DowntimeReason.objects.get_or_create(
            name='Ожидание самосвалов',
            defaults={
                'short_label': 'Ожидание самосвалов',
                'show_for_excavator_operator': True,
            },
        )
        trip_fixtures.ExcavatorWorkServerIntegrationTests.setUp(self)
        from shifts.models import EmployeeShift

        self.shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        self.assignment = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        self.url = reverse('offline_events_sync')
        self.session_cookie = self.client.cookies['sessionid'].value
        driver_client = Client()
        driver_session = driver_client.session
        driver_session['employee_access_id'] = self.driver_access.id
        driver_session.save()
        self.driver_session_cookie = driver_client.cookies['sessionid'].value

    def event(self, event_id, sequence):
        return {
            'event_id': event_id,
            'event_type': 'excavator.trip.loaded',
            'format_version': 1,
            'occurred_at': timezone.now().isoformat(),
            'sequence': sequence,
            'depends_on': [],
            'shift_id': self.shift.id,
            'equipment_id': self.excavator.id,
            'local_trip_id': f'local-{event_id}',
            'payload': {
                'truck_id': self.truck.id,
                'assignment_id': self.assignment.id,
                'dump_point_id': self.dump_point.id,
                'rock_type_id': self.rock.id,
                'manual_control': True,
                'loading_horizon': '125',
                'loading_block': '4',
                'transport_distance_km': '4.20',
            },
        }

    def driver_event(self, event_id, sequence):
        return OfflineEventSyncTests.driver_manual_event(self, event_id, sequence)

    def driver_cancel_event(self, loaded, event_id, sequence, trip_id):
        return OfflineEventSyncTests.driver_manual_cancel_event(
            self,
            loaded,
            event_id,
            sequence,
            trip_id=trip_id,
        )

    def post_from_thread(
        self,
        event,
        device_id,
        *,
        role_code='excavator_operator',
        session_cookie=None,
    ):
        close_old_connections()
        client = Client()
        client.cookies['sessionid'] = session_cookie or self.session_cookie
        response = client.post(
            self.url,
            data=json.dumps({
                'protocol_version': 1,
                'role_code': role_code,
                'device_id': device_id,
                'events': [event],
            }),
            content_type='application/json',
        )
        close_old_connections()
        return response.status_code, response.json()['results'][0]

    def parallel_posts(self, requests):
        """Start every request on its own Django connection at one barrier."""
        barrier = Barrier(len(requests))

        def submit(request):
            close_old_connections()
            barrier.wait(timeout=10)
            return self.post_from_thread(*request)

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            return list(pool.map(submit, requests))

    def test_removed_cooldown_root_parallel_retries_create_one_effect(self):
        root, _child, _grandchild, receipts, received_times = (
            self._removed_cooldown_chain_fixture(
                'pg-removed-cooldown-root', first_sequence=501,
            )
        )

        parallel = self.parallel_posts([
            (root, 'device-test-001'),
            (root, 'device-test-001'),
        ])
        self.assertEqual([status for status, _result in parallel], [200, 200], parallel)
        self.assertTrue(
            all(
                result['status'] in {'accepted', 'deduplicated', 'retry'}
                for _, result in parallel
            ),
            parallel,
        )

        final = self.post_from_thread(root, 'device-test-001')[1]
        self.assertIn(final['status'], {'accepted', 'deduplicated'}, final)
        receipt = receipts[root['event_id']]
        receipt.refresh_from_db()
        expected_occurred_at = timezone.datetime.fromisoformat(root['occurred_at'])
        self.assertEqual(receipt.status, 'accepted')
        self.assertEqual(receipt.occurred_at, expected_occurred_at)
        self.assertEqual(receipt.received_at, received_times[root['event_id']])
        self.assertEqual(
            receipt.result_payload['conflict_recovery'],
            {
                'reason': 'removed_refusal',
                'original_code': 'post_unload_cooldown',
                'root_event_ids': [root['event_id']],
            },
        )
        self.assertEqual(OfflineFieldEvent.objects.filter(event_id=root['event_id']).count(), 1)
        self.assertEqual(Trip.objects.count(), 1)
        trip = Trip.objects.get()
        self.assertEqual(trip.loaded_at, expected_occurred_at)
        self.assertEqual(
            TripClientAction.objects.filter(client_action_id=root['event_id']).count(),
            1,
        )

    def test_removed_cooldown_root_and_child_overlap_then_converge(self):
        root, child, _grandchild, receipts, received_times = (
            self._removed_cooldown_chain_fixture(
                'pg-removed-cooldown-chain', first_sequence=511,
            )
        )

        parallel = self.parallel_posts([
            (root, 'device-test-001'),
            (child, 'device-test-001'),
        ])
        self.assertEqual([status for status, _result in parallel], [200, 200], parallel)
        self.assertTrue(
            all(
                result['status'] in {'accepted', 'deduplicated', 'conflict', 'retry'}
                for _, result in parallel
            ),
            parallel,
        )

        root_final = self.post_from_thread(root, 'device-test-001')[1]
        child_final = self.post_from_thread(child, 'device-test-001')[1]
        self.assertIn(root_final['status'], {'accepted', 'deduplicated'}, root_final)
        self.assertIn(child_final['status'], {'accepted', 'deduplicated'}, child_final)

        expected_root_recovery = {
            'reason': 'removed_refusal',
            'original_code': 'post_unload_cooldown',
            'root_event_ids': [root['event_id']],
        }
        expected_child_recovery = {
            'reason': 'removed_refusal_chain',
            'root_event_ids': [root['event_id']],
        }
        root_receipt = receipts[root['event_id']]
        child_receipt = receipts[child['event_id']]
        root_receipt.refresh_from_db()
        child_receipt.refresh_from_db()
        self.assertEqual(root_receipt.status, 'accepted')
        self.assertEqual(child_receipt.status, 'accepted')
        self.assertEqual(root_receipt.result_payload['conflict_recovery'], expected_root_recovery)
        self.assertEqual(child_receipt.result_payload['dependency_recovery'], expected_child_recovery)
        for event, receipt in ((root, root_receipt), (child, child_receipt)):
            self.assertEqual(receipt.occurred_at, timezone.datetime.fromisoformat(event['occurred_at']))
            self.assertEqual(receipt.received_at, received_times[event['event_id']])
            self.assertEqual(receipt.sequence, event['sequence'])
            self.assertEqual(receipt.depends_on, event['depends_on'])
            self.assertEqual(receipt.payload, event['payload'])
            self.assertEqual(OfflineFieldEvent.objects.filter(event_id=event['event_id']).count(), 1)
            self.assertEqual(TripClientAction.objects.filter(client_action_id=event['event_id']).count(), 1)

        self.assertEqual(Trip.objects.count(), 1)
        trip = Trip.objects.get()
        self.assertEqual(trip.loaded_at, root_receipt.occurred_at)
        self.assertEqual(trip.cancelled_at, child_receipt.occurred_at)
        self.assertEqual(trip.status, TripStatus.CANCELLED)

    def test_same_event_parallel_requests_create_one_trip(self):
        event = self.event('parallel-same-event', 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda _: self.post_from_thread(event, 'parallel-device-001'),
                range(2),
            ))

        self.assertEqual([item[0] for item in results], [200, 200])
        self.assertEqual(
            sorted(item[1]['status'] for item in results),
            ['accepted', 'deduplicated'],
        )
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(OfflineFieldEvent.objects.count(), 1)
        self.assertEqual(TripClientAction.objects.filter(action_type='truck_loaded').count(), 1)

    def test_same_driver_manual_event_parallel_requests_create_one_trip(self):
        event = self.driver_event('parallel-driver-same-event', 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda _: self.post_from_thread(
                    event,
                    'parallel-driver-device-001',
                    role_code='driver',
                    session_cookie=self.driver_session_cookie,
                ),
                range(2),
            ))

        self.assertEqual([item[0] for item in results], [200, 200])
        self.assertEqual(
            sorted(item[1]['status'] for item in results),
            ['accepted', 'deduplicated'],
        )
        self.assertEqual(Trip.objects.count(), 1)
        trip = Trip.objects.get()
        self.assertEqual(OfflineFieldEvent.objects.count(), 1)
        self.assertEqual(
            TripClientAction.objects.filter(
                trip=trip,
                action_type='driver_manual_loaded',
            ).count(),
            1,
        )

    def test_driver_and_excavator_parallel_loads_converge_to_one_trip(self):
        driver_event = self.driver_event('parallel-driver-load', 1)
        excavator_event = self.event('parallel-excavator-load', 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    self.post_from_thread,
                    driver_event,
                    'parallel-driver-device-002',
                    role_code='driver',
                    session_cookie=self.driver_session_cookie,
                ),
                pool.submit(
                    self.post_from_thread,
                    excavator_event,
                    'parallel-excavator-device-002',
                ),
            ]
            results = [future.result() for future in futures]

        trip = Trip.objects.get()
        diagnostic = {
            'results': results,
            'trip': {
                'excavator_id': trip.excavator_id,
                'truck_id': trip.truck_id,
                'dump_point_id': trip.dump_point_id,
                'rock_type_id': trip.rock_type_id,
                'loading_horizon': trip.loading_horizon,
                'loading_block': trip.loading_block,
                'free_bucket_acceptance_id': getattr(trip, 'free_bucket_acceptance_id', None),
            },
            'driver_payload': driver_event['payload'],
        }
        self.assertEqual([item[0] for item in results], [200, 200], results)
        self.assertEqual(
            [item[1]['status'] for item in results],
            ['accepted', 'accepted'],
            diagnostic,
        )
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(trip.loading_shift_id, self.shift.id)
        self.assertEqual(trip.excavator_operator_id, self.operator.id)
        self.assertEqual(
            {item[1]['server_ids']['trip_id'] for item in results},
            {trip.id},
        )
        self.assertEqual(
            set(TripClientAction.objects.filter(trip=trip).values_list('action_type', flat=True)),
            {'driver_manual_loaded', 'truck_loaded'},
        )
        self.assertEqual(
            set(OfflineFieldEvent.objects.filter(trip=trip).values_list('event_type', flat=True)),
            {'driver.trip.loaded', 'excavator.trip.loaded'},
        )
        self.assertEqual(trip.driver_id, self.driver.id)
        self.assertEqual(trip.driver_control_shift_id, self.truck_shift.id)
        self.assertTrue(trip.driver_participation_recorded)

    def test_driver_cancel_racing_actual_excavator_load_keeps_one_open_trip(self):
        driver_event = self.driver_event('parallel-driver-before-cancel', 1)
        _, driver_result = self.post_from_thread(
            driver_event,
            'parallel-driver-cancel-device',
            role_code='driver',
            session_cookie=self.driver_session_cookie,
        )
        self.assertEqual(driver_result['status'], 'accepted', driver_result)
        first_trip_id = driver_result['server_ids']['trip_id']
        cancel_event = self.driver_cancel_event(
            driver_event,
            'parallel-driver-cancel',
            2,
            first_trip_id,
        )
        excavator_event = self.event('parallel-excavator-actual-after-cancel', 1)
        excavator_event['occurred_at'] = (
            timezone.datetime.fromisoformat(driver_event['occurred_at']) + timedelta(milliseconds=500)
        ).isoformat()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    self.post_from_thread,
                    cancel_event,
                    'parallel-driver-cancel-device',
                    role_code='driver',
                    session_cookie=self.driver_session_cookie,
                ),
                pool.submit(
                    self.post_from_thread,
                    excavator_event,
                    'parallel-excavator-after-cancel-device',
                ),
            ]
            results = [future.result() for future in futures]

        self.assertEqual([item[0] for item in results], [200, 200], results)
        self.assertEqual(results[1][1]['status'], 'accepted', results)
        self.assertIn(results[0][1]['status'], {'accepted', 'conflict'}, results)
        self.assertEqual(
            Trip.objects.filter(status=TripStatus.LOADED_WAITING_UNLOAD).count(),
            1,
            results,
        )
        self.assertEqual(
            TripClientAction.objects.filter(action_type='truck_loaded').count(),
            1,
            results,
        )

    def test_two_devices_racing_for_truck_do_not_create_two_open_trips(self):
        """Правило пользователя: машинист — истина, сервер не отклоняет.

        Оба устройства грузят один и тот же самосвал одновременно — сервер
        принимает оба (никаких отказов из-за гонки), но advisory-lock
        trip_load_pair сериализует их в БД: победитель гонки открывает рейс,
        второй либо сливается с ним же (то же окно погрузки), либо застаёт
        его уже открытым и проходит тем же приёмом, что и обычный «чужой»
        рейс — закрывает старый как UNCONTROLLED и открывает свой. В любом
        исходе на самосвале ровно один ОТКРЫТЫЙ рейс, никакого
        IntegrityError и никакого дубля.
        """
        events = [
            (self.event('parallel-device-a-load', 1), 'parallel-device-a'),
            (self.event('parallel-device-b-load', 1), 'parallel-device-b'),
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda args: self.post_from_thread(*args), events))

        statuses = [item[1]['status'] for item in results]
        self.assertEqual(statuses, ['accepted', 'accepted'], results)
        self.assertEqual(OfflineFieldEvent.objects.count(), 2)

        all_trips = list(Trip.objects.filter(truck=self.truck).order_by('id'))
        open_trips = [t for t in all_trips if t.status == TripStatus.LOADED_WAITING_UNLOAD]
        self.assertEqual(len(open_trips), 1, f'ожидался ровно один открытый рейс, рейсы: {all_trips}')
        self.assertIn(len(all_trips), (1, 2), f'неожиданное число рейсов: {all_trips}')
        if len(all_trips) == 2:
            uncontrolled = [t for t in all_trips if t.status == TripStatus.UNCONTROLLED]
            self.assertEqual(len(uncontrolled), 1, f'второй рейс должен быть UNCONTROLLED: {all_trips}')
            self.assertEqual(uncontrolled[0].superseded_by_id, open_trips[0].id)

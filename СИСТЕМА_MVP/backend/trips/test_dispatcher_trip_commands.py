import inspect
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import resolve, reverse
from django.utils import timezone

from core.models import OperationalStateEvent
from core.production_time import production_shift_bounds, production_shift_context
from references.models import DumpPoint, Equipment, EquipmentModel, EquipmentType, RockType, TruckCapacityRule
from reports.dispatcher_shift_forms import build_excavation_rows, load_shift_trips, shift_meta
from reports.hourly_grid import build_hourly_grid
from reports.hourly_max import build_hourly_max
from shifts.models import EmployeeShift
from users.models import Employee, EmployeeAccess, Role

from . import dispatcher_trip_commands
from . import views as trips_views
from .models import (
    DispatcherActionLog,
    DispatcherActionType,
    FreeBucketAcceptance,
    FreeBucketAcceptanceStatus,
    Trip,
    TripStatus,
)


class DispatcherTripCommandBoundaryTests(SimpleTestCase):
    def test_cancel_url_keeps_public_views_facade(self):
        match = resolve(reverse('dispatcher_cancel_trip', kwargs={'trip_id': 17}))

        self.assertIs(match.func, trips_views.dispatcher_cancel_trip_view)

    def test_complete_url_keeps_public_views_facade(self):
        match = resolve(reverse('dispatcher_complete_trip', kwargs={'trip_id': 17}))

        self.assertIs(match.func, trips_views.dispatcher_complete_trip_view)

    def test_manual_url_keeps_public_views_facade(self):
        match = resolve(
            reverse('dispatcher_manual_trip', kwargs={'equipment_id': 17}),
        )

        self.assertIs(match.func, trips_views.dispatcher_manual_trip_view)

    def test_public_cancel_view_is_thin_trip_command_facade(self):
        source = inspect.getsource(trips_views.dispatcher_cancel_trip_view)

        self.assertIn('_execute_dispatcher_cancel_trip(', source)
        self.assertIn('lock_mutation_access=lock_dispatcher_mutation_access', source)
        self.assertIn('reconcile_excavator=reconcile_excavator_waiting_for_trucks', source)
        self.assertIn('action_logger=log_dispatcher_action', source)
        self.assertNotIn('Trip.objects', source)
        self.assertNotIn('lock_production_state', source)
        self.assertNotIn('bump_operational_state', source)
        self.assertNotIn('close_free_bucket_acceptance_for_trip', source)

    def test_public_complete_view_is_thin_trip_command_facade(self):
        source = inspect.getsource(trips_views.dispatcher_complete_trip_view)

        self.assertIn('_execute_dispatcher_complete_trip(', source)
        self.assertIn('lock_mutation_access=lock_dispatcher_mutation_access', source)
        self.assertIn('finalize_trip=finalize_trip_unloaded', source)
        self.assertIn('action_logger=log_dispatcher_action', source)
        self.assertNotIn('Trip.objects', source)
        self.assertNotIn('EmployeeShift.objects', source)
        self.assertNotIn('lock_production_state', source)
        self.assertNotIn('bump_operational_state', source)

    def test_public_manual_view_is_thin_trip_command_facade(self):
        source = inspect.getsource(trips_views.dispatcher_manual_trip_view)

        self.assertIn('_execute_dispatcher_manual_trip(', source)
        self.assertIn('lock_mutation_access=lock_dispatcher_mutation_access', source)
        self.assertIn('format_datetime=format_dispatcher_datetime', source)
        self.assertIn('action_logger=log_dispatcher_action', source)
        self.assertNotIn('Trip.objects', source)
        self.assertNotIn('Equipment.objects', source)
        self.assertNotIn('EmployeeShift.objects', source)
        self.assertNotIn('bump_operational_state', source)


class DispatcherTripFacadeDelegationTests(TestCase):
    def test_cancel_facade_injects_views_patch_seams(self):
        request = RequestFactory().post('/dispatcher/trips/17/cancel/')
        expected = HttpResponse(status=302)
        with patch.object(
            trips_views,
            '_execute_dispatcher_cancel_trip',
            return_value=expected,
        ) as execute:
            response = trips_views.dispatcher_cancel_trip_view(request, trip_id=17)

        self.assertIs(response, expected)
        execute.assert_called_once_with(
            request,
            17,
            lock_mutation_access=trips_views.lock_dispatcher_mutation_access,
            reconcile_excavator=trips_views.reconcile_excavator_waiting_for_trucks,
            action_logger=trips_views.log_dispatcher_action,
        )

    def test_complete_facade_injects_views_patch_seams(self):
        request = RequestFactory().post('/dispatcher/trips/17/complete/')
        expected = HttpResponse(status=302)
        with patch.object(
            trips_views,
            '_execute_dispatcher_complete_trip',
            return_value=expected,
        ) as execute:
            response = trips_views.dispatcher_complete_trip_view(request, trip_id=17)

        self.assertIs(response, expected)
        execute.assert_called_once_with(
            request,
            17,
            lock_mutation_access=trips_views.lock_dispatcher_mutation_access,
            finalize_trip=trips_views.finalize_trip_unloaded,
            action_logger=trips_views.log_dispatcher_action,
        )

    def test_manual_facade_injects_views_patch_seams(self):
        request = RequestFactory().post('/dispatcher/trucks/17/manual-trip/')
        expected = HttpResponse(status=302)
        with patch.object(
            trips_views,
            '_execute_dispatcher_manual_trip',
            return_value=expected,
        ) as execute:
            response = trips_views.dispatcher_manual_trip_view(
                request,
                equipment_id=17,
            )

        self.assertIs(response, expected)
        execute.assert_called_once_with(
            request,
            17,
            lock_mutation_access=trips_views.lock_dispatcher_mutation_access,
            format_datetime=trips_views.format_dispatcher_datetime,
            shift_deadline=trips_views.shift_auto_close_at,
            action_logger=trips_views.log_dispatcher_action,
        )


class DispatcherTripCommandTests(TestCase):
    def setUp(self):
        self.dispatcher_role = Role.objects.create(
            code='dispatcher',
            name='Диспетчер',
        )
        self.dispatcher = Employee.objects.create(
            full_name='Диспетчер отмены рейса',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        self.access = EmployeeAccess.objects.create(
            employee=self.dispatcher,
            role=self.dispatcher_role,
            access_code='TRIP-CANCEL-COMMAND',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        self.driver = Employee.objects.create(
            full_name='Водитель служебного завершения рейса',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        self.shift = EmployeeShift.objects.create(
            employee=self.dispatcher,
            shift_type='day',
            workplace_code='dispatcher',
            opened_at=timezone.now(),
            opened_by=self.dispatcher,
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.truck = Equipment.objects.create(
            equipment_type=truck_type,
            garage_number='TRIP-CANCEL-TRUCK',
        )
        self.excavator = Equipment.objects.create(
            equipment_type=excavator_type,
            garage_number='TRIP-CANCEL-EXCAVATOR',
        )
        self.driver_shift = EmployeeShift.objects.create(
            employee=self.driver,
            shift_type='day',
            workplace_code='driver',
            equipment=self.truck,
            opened_at=timezone.now(),
            opened_by=self.driver,
        )
        self.rock = RockType.objects.create(
            name='Руда для отмены рейса',
            density=Decimal('2.5000'),
        )
        self.dump_point = DumpPoint.objects.create(name='Склад отмены рейса')
        session = self.client.session
        session['employee_access_id'] = self.access.id
        session.save()

    def create_trip(self, *, status=TripStatus.LOADED_WAITING_UNLOAD):
        return Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3=Decimal('47.00'),
            tonnage=Decimal('117.50'),
            status=status,
        )

    def post_cancel(self, trip, **payload):
        data = {'reason': '  Ошибка маршрута  ', **payload}
        return self.client.post(
            reverse('dispatcher_cancel_trip', args=[trip.id]),
            data,
        )

    def post_complete(self, trip, **payload):
        data = {'reason': '  Подтверждено диспетчером  ', **payload}
        return self.client.post(
            reverse('dispatcher_complete_trip', args=[trip.id]),
            data,
        )

    def edit_trip(self, trip, **overrides):
        return self.client.post(reverse('dispatcher_edit_trip', args=[trip.pk]), {
            'edit_marker': dispatcher_trip_commands.dispatcher_trip_edit_marker(trip),
            'reason': 'Исправлено по журналу погрузки',
            'excavator_id': trip.excavator_id, 'rock_type_id': trip.rock_type_id,
            'dump_point_id': trip.actual_dump_point_id or trip.dump_point_id,
            **overrides,
        })

    def test_edit_completed_trip_moves_reports_to_correct_excavator_and_keeps_active_route(self):
        model = EquipmentModel.objects.create(
            equipment_type=self.truck.equipment_type, name='Модель для проверки правки', body_volume_m3=Decimal('47'),
        )
        self.truck.model = model
        self.truck.save(update_fields=['model'])
        rock = RockType.objects.create(name='Скальная для проверки правки', density=Decimal('3'))
        TruckCapacityRule.objects.create(equipment_model=model, rock_type=rock, volume_m3=Decimal('41'))
        dump = DumpPoint.objects.create(name='Правильный отвал')
        source = Equipment.objects.create(equipment_type=self.excavator.equipment_type, garage_number='EDIT-NEW')
        period = production_shift_context(timezone.now())
        start, _ = production_shift_bounds(period.production_date, period.shift_type)
        moment = start + timedelta(hours=2)
        loading_shift = EmployeeShift.objects.create(
            employee=self.driver, shift_type=period.shift_type, workplace_code='excavator_operator',
            equipment=source, opened_at=moment - timedelta(minutes=1),
            closed_at=moment + timedelta(minutes=1),
        )
        trip = self.create_trip(status=TripStatus.COMPLETED)
        trip.completed_at = trip.loaded_at = moment
        trip.unloading_shift = self.driver_shift
        trip.loading_horizon = '135'
        trip.transport_distance_km = Decimal('1.50')
        trip.save()
        active = self.create_trip()
        history = self.client.get(reverse('dispatcher_trip_history', args=[self.truck.pk])).json()
        rows = {row['id']: row for row in history['trips']}
        self.assertIn('edit_url', rows[trip.pk])
        self.assertIn('edit_url', rows[active.pk])
        self.assertNotIn('cancel_url', rows[active.pk])
        self.assertNotIn(self.truck.pk, [row['id'] for row in history['edit_options']['excavator']])

        initial_marker = rows[trip.pk]['edit_marker']
        response = self.edit_trip(trip, excavator_id=source.pk, rock_type_id=rock.pk, dump_point_id=dump.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.edit_trip(trip, edit_marker=initial_marker, dump_point_id=dump.pk).status_code, 409)
        trip.refresh_from_db()
        self.assertEqual((trip.loading_shift, trip.excavator_operator), (loading_shift, loading_shift.employee))
        self.assertEqual((trip.unloading_shift, trip.loaded_at, trip.completed_at), (self.driver_shift, moment, moment))
        self.assertEqual((trip.dump_point, trip.actual_dump_point, trip.assigned_dump_point), (dump, dump, self.dump_point))
        self.assertEqual((trip.volume_m3, trip.tonnage), (Decimal('41'), Decimal('123')))
        self.assertEqual(trip.loading_location, '')
        self.assertIsNone(trip.transport_distance_km)
        active.refresh_from_db()
        self.assertEqual((active.status, active.excavator, active.dump_point), (TripStatus.LOADED_WAITING_UNLOAD, self.excavator, self.dump_point))

        report = load_shift_trips(period.production_date, period.shift_type)
        report_rows, totals, _ = build_excavation_rows(report, [], shift_meta(period.production_date, period.shift_type))
        self.assertEqual(len(report_rows), 1)
        self.assertEqual((report_rows[0]['excavator'], report_rows[0]['dump_point']), (source, str(dump)))
        self.assertEqual(totals['volume'], Decimal('41'))
        log = DispatcherActionLog.objects.get(action_type=DispatcherActionType.REPORT_SOURCE_CORRECTION)
        self.assertIn(f'{self.excavator} → {source}', log.duty_detail)
        event = OperationalStateEvent.objects.get(reason='Trip:dispatcher_edit_trip')
        self.assertEqual(event.payload['previous_excavator_id'], self.excavator.pk)

        cancel_data = {'completed_marker': rows[trip.pk]['completed_marker'], 'reason': 'Дубль в журнале'}
        self.assertEqual(self.post_cancel(trip, edit_marker=initial_marker, **cancel_data).status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.post_cancel(trip, edit_marker=dispatcher_trip_commands.dispatcher_trip_edit_marker(trip), **cancel_data)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        self.assertEqual(load_shift_trips(period.production_date, period.shift_type), [])
        active.refresh_from_db()
        self.assertEqual(active.status, TripStatus.LOADED_WAITING_UNLOAD)

    def test_edit_rejects_cancelled_trip_a_truck_as_source_and_no_reason(self):
        trip = self.create_trip(status=TripStatus.COMPLETED)
        self.assertEqual(self.edit_trip(trip, reason=' ').status_code, 400)
        self.assertEqual(self.edit_trip(trip, excavator_id=self.truck.pk).status_code, 400)
        cancelled = self.create_trip(status=TripStatus.CANCELLED)
        self.assertEqual(self.edit_trip(cancelled).status_code, 409)
        self.assertFalse(OperationalStateEvent.objects.filter(reason='Trip:dispatcher_edit_trip').exists())

    def test_edit_from_either_card_without_driver_keeps_load_and_does_not_confirm_unloading(self):
        now = timezone.now()
        self.shift.shift_type = production_shift_context(now).shift_type
        self.shift.save(update_fields=['shift_type'])
        self.driver_shift.closed_at = now
        self.driver_shift.save(update_fields=['closed_at'])
        self.truck.garage_number = '31'
        self.truck.save(update_fields=['garage_number'])
        point = DumpPoint.objects.create(name='ККД')
        urls = [
            reverse('dispatcher_trip_history', args=[self.truck.pk]),
            reverse('dispatcher_excavator_trip_history', args=[self.excavator.pk]),
        ]
        trip = self.create_trip()
        trip.loaded_at = now
        trip.driver_participation_recorded = True
        trip.actual_dump_point = None
        trip.save()
        for state in (TripStatus.LOADED_WAITING_UNLOAD, TripStatus.UNCONTROLLED):
            if state == TripStatus.UNCONTROLLED:
                trip.status = state
                trip.operationally_closed_at = now
                trip.save(update_fields=['status', 'operationally_closed_at'])
            for url, target in zip(urls, (point, self.dump_point)):
                rows = [self.client.get(path).json()['trips'][0] for path in urls]
                self.assertEqual(rows[0]['edit_marker'], rows[1]['edit_marker'])
                self.assertIn('31', rows[1]['route'])
                for row in rows:
                    self.assertNotIn('cancel_url', row)
                    self.assertEqual(row['id'], trip.pk)
                    self.assertIn('edit_url', row)
                response = self.edit_trip(trip, edit_marker=rows[0]['edit_marker'], dump_point_id=target.pk)
                self.assertEqual(response.status_code, 200, response.content)
                trip.refresh_from_db()
                self.assertEqual((trip.status, trip.loaded_at, trip.assigned_dump_point, trip.dump_point),
                                 (state, now, target, target))
                self.assertIsNone(trip.actual_dump_point)
                self.assertIsNone(trip.completed_at)
                self.assertIsNone(trip.unloading_shift_id)
                self.assertIsNone(trip.driver_control_shift_id)
                self.assertEqual(self.client.get(url).json()['trips'][0]['dump_point']['id'], target.pk)
                self.assertEqual(self.edit_trip(trip, edit_marker=rows[1]['edit_marker']).status_code, 409)
                self.assertEqual(OperationalStateEvent.objects.filter(
                    reason='Trip:dispatcher_edit_trip').latest('pk').payload['status'], state)
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(DispatcherActionLog.objects.filter(
            trip=trip, action_type=DispatcherActionType.REPORT_SOURCE_CORRECTION).count(), 4)

    def test_driver_can_unload_corrected_route_and_late_save_cannot_overwrite_it(self):
        trip = self.create_trip()
        trip.driver_control_shift = self.driver_shift
        trip.loaded_at = timezone.now()
        trip.save()
        dump = DumpPoint.objects.create(name='Другая точка')
        self.assertEqual(self.edit_trip(trip, dump_point_id=dump.pk).status_code, 200)
        trip.refresh_from_db()
        self.assertEqual((trip.driver_control_shift, trip.status, trip.actual_dump_point),
                         (self.driver_shift, TripStatus.LOADED_WAITING_UNLOAD, dump))
        stale = dispatcher_trip_commands.dispatcher_trip_edit_marker(trip)
        self.assertTrue(trips_views.finalize_trip_unloaded(trip, driver=self.driver, unloading_shift=self.driver_shift))
        self.assertEqual(self.edit_trip(trip, edit_marker=stale, dump_point_id=self.dump_point.pk).status_code, 409)
        trip.refresh_from_db()
        self.assertEqual((trip.status, trip.actual_dump_point, trip.unloading_shift),
                         (TripStatus.COMPLETED, dump, self.driver_shift))

    def test_unconfirmed_previous_production_shift_and_wrong_equipment_are_not_editable(self):
        trip = self.create_trip(status=TripStatus.UNCONTROLLED)
        trip.loaded_at = timezone.now() - timedelta(days=2)
        trip.save(update_fields=['loaded_at'])
        self.assertEqual(self.edit_trip(trip, dump_point_id=DumpPoint.objects.create(name='Новый отвал').pk).status_code, 409)
        url = reverse('dispatcher_excavator_trip_history', args=[self.truck.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertFalse(self.client.get(reverse('dispatcher_excavator_trip_history',
                                                args=[self.excavator.pk])).json()['trips'])

    def test_edit_from_both_cards_moves_one_passive_load_between_unstaffed_excavators_and_reports(self):
        day = timezone.localdate()
        start, end = production_shift_bounds(day, 'day')
        now = start + timedelta(hours=3)
        self.shift.opened_at = start
        self.shift.save(update_fields=['opened_at'])
        self.driver_shift.delete()
        self.excavator.garage_number = '5'
        self.excavator.save(update_fields=['garage_number'])
        other = Equipment.objects.create(equipment_type=self.excavator.equipment_type, garage_number='8')
        kkd = DumpPoint.objects.create(name='ККД')
        trip = self.create_trip(status=TripStatus.UNCONTROLLED)
        trip.loaded_at = now - timedelta(minutes=10)
        trip.actual_dump_point = None
        trip.driver_participation_recorded = True
        trip.save()
        truck = reverse('dispatcher_trip_history', args=[self.truck.pk])
        first = reverse('dispatcher_excavator_trip_history', args=[self.excavator.pk])
        second = reverse('dispatcher_excavator_trip_history', args=[other.pk])
        with patch('django.utils.timezone.now', return_value=now):
            for source, target, point, current, previous in (
                (truck, other, kkd, second, first),
                (second, self.excavator, self.dump_point, first, second),
            ):
                row, = self.client.get(source).json()['trips']
                response = self.client.post(row['edit_url'], {
                    'edit_marker': row['edit_marker'], 'reason': 'Исправлено по рации',
                    'excavator_id': target.pk, 'dump_point_id': point.pk, 'rock_type_id': self.rock.pk,
                })
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.client.get(previous).json()['trips'], [])
                for url in (truck, current):
                    item, = self.client.get(url).json()['trips']
                    self.assertEqual((item['id'], item['excavator']['id'], item['dump_point']['id']),
                                     (trip.pk, target.pk, point.pk))
                grid = build_hourly_grid(day, 'day')
                self.assertEqual((grid['trips'], grid['volume']), (1, 47))
                active, = [r for r in grid['rows'] if r['trips']]
                self.assertEqual((active['id'], list(active['points'])), (target.pk, [point.pk]))
                page = self.client.get(reverse('dispatcher_shift_hourly_grid'), {
                    'date': day.isoformat(), 'shift_type': 'day',
                })
                self.assertContains(page, '<b>Без подтверждения</b>')
                self.assertNotContains(page, '<b>В пути</b>')
                report = build_hourly_max(day, 'day', '6', now=end)
                loaded, = [r for r in report['rows'] if r['actual']]
                self.assertEqual((loaded['name'], loaded['points'], loaded['actual']),
                                 (f'Экс№{target.garage_number}', point.name, '47'))
        trip.refresh_from_db()
        self.assertIsNone(trip.completed_at)
        self.assertIsNone(trip.loading_shift_id)
        self.assertEqual(trip.status, TripStatus.UNCONTROLLED)

    def test_change_source_and_rock_of_passive_load_does_not_move_the_truck(self):
        self.truck.model = EquipmentModel.objects.create(
            name='БелАЗ 31', equipment_type=self.truck.equipment_type, body_volume_m3=Decimal('51'),
        )
        self.truck.save(update_fields=['model'])
        rock = RockType.objects.create(name='Рыхлая', density=Decimal('1.50'))
        other = Equipment.objects.create(equipment_type=self.excavator.equipment_type, garage_number='8')
        trip = self.create_trip(status=TripStatus.UNCONTROLLED)
        trip.loaded_at = timezone.now()
        trip.driver_participation_recorded = True
        trip.actual_dump_point = None
        trip.save()
        current = self.create_trip()
        self.assertEqual(self.edit_trip(trip, excavator_id=other.pk, rock_type_id=rock.pk).status_code, 200)
        trip.refresh_from_db()
        current.refresh_from_db()
        self.assertEqual((trip.status, trip.excavator, trip.rock_type), (TripStatus.UNCONTROLLED, other, rock))
        self.assertEqual((trip.volume_m3, trip.tonnage), (Decimal('51'), Decimal('76.50')))
        self.assertIsNone(trip.actual_dump_point)
        self.assertEqual((current.excavator, current.status), (self.excavator, TripStatus.LOADED_WAITING_UNLOAD))
        event = OperationalStateEvent.objects.get(reason='Trip:dispatcher_edit_trip')
        self.assertCountEqual(event.payload['excavator_ids'], [self.excavator.pk, other.pk])

    def test_edit_open_free_bucket_observes_saved_points_and_does_not_close_reservation(self):
        trip = self.create_trip()
        now = timezone.now()
        point = DumpPoint.objects.create(name='Вторая точка ковша')
        other = DumpPoint.objects.create(name='Точка другого забоя')
        acceptance = FreeBucketAcceptance.objects.create(
            client_acceptance_id='edit-free-bucket', truck=self.truck, excavator=self.excavator,
            operator=self.dispatcher, loading_shift=self.shift, status=FreeBucketAcceptanceStatus.USED,
            occurred_at=now, received_at=now, accepted_at=now, used_at=now, used_trip=trip,
            work_context_snapshot={'used_dump_points': [{'id': self.dump_point.pk}, {'id': point.pk}]},
        )
        history = self.client.get(reverse('dispatcher_trip_history', args=[self.truck.pk])).json()
        self.assertEqual(history['trips'][0]['bucket_point_ids'], [self.dump_point.pk, point.pk])
        self.assertEqual(self.edit_trip(trip, dump_point_id=other.pk).status_code, 400)
        self.assertEqual(self.edit_trip(trip, dump_point_id=point.pk).status_code, 200)
        acceptance.refresh_from_db()
        self.assertEqual(acceptance.status, FreeBucketAcceptanceStatus.USED)
        self.assertEqual(acceptance.used_trip.assigned_dump_point_id, point.pk)

    def test_edit_requires_dispatcher_shift_and_role(self):
        trip = self.create_trip()
        self.shift.closed_at = timezone.now()
        self.shift.save(update_fields=['closed_at'])
        self.assertEqual(self.edit_trip(trip).status_code, 403)
        self.access.role = Role.objects.create(code='manager', name='Руководитель')
        self.access.save(update_fields=['role'])
        self.assertEqual(self.client.get(reverse('dispatcher_excavator_trip_history',
                                                 args=[self.excavator.pk])).status_code, 403)
        self.assertEqual(self.edit_trip(trip).status_code, 403)
        self.assertFalse(DispatcherActionLog.objects.filter(trip=trip).exists())

    @staticmethod
    def messages_text(response):
        return [str(message) for message in get_messages(response.wsgi_request)]

    @staticmethod
    def cancel_events():
        return OperationalStateEvent.objects.filter(
            reason='Trip:dispatcher_cancel_trip',
        )

    @staticmethod
    def complete_events():
        return OperationalStateEvent.objects.filter(
            reason='Trip:dispatcher_complete_trip',
        )

    def test_completed_correction_writes_full_audit_contract(self):
        trip = self.create_trip(status=TripStatus.COMPLETED)
        trip.completed_at = timezone.now()
        trip.unloading_shift = self.driver_shift
        trip.save(update_fields=['completed_at', 'unloading_shift'])
        used_at = timezone.now()
        acceptance = FreeBucketAcceptance.objects.create(
            client_acceptance_id='trip-cancel-free-bucket',
            truck=self.truck,
            excavator=self.excavator,
            operator=self.dispatcher,
            loading_shift=self.shift,
            status=FreeBucketAcceptanceStatus.USED,
            occurred_at=used_at,
            received_at=used_at,
            accepted_at=used_at,
            used_at=used_at,
            used_trip=trip,
        )

        response = self.post_cancel(
            trip,
            completed_marker=trip.completed_at.isoformat(),
            truck='TRIP-CANCEL-TRUCK',
            show_pending_assignments='1',
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            f"{reverse('dispatcher_control')}?"
            'truck=TRIP-CANCEL-TRUCK&show_pending_assignments=1',
        )
        trip.refresh_from_db()
        acceptance.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        self.assertIsNotNone(trip.cancelled_at)
        self.assertEqual(acceptance.status, FreeBucketAcceptanceStatus.USED)
        self.assertIsNone(acceptance.closed_at)

        action = DispatcherActionLog.objects.get()
        self.assertEqual(action.actor, self.dispatcher)
        self.assertEqual(action.action_type, DispatcherActionType.CANCEL_TRIP)
        self.assertEqual(action.trip, trip)
        self.assertEqual(action.reason, 'Ошибка маршрута')
        self.assertEqual(
            action.target_summary,
            f'{self.truck} -> {self.dump_point}',
        )

        event = self.cancel_events().get(
            object_type='Trip',
            object_id=str(trip.id),
        )
        self.assertEqual(event.key, 'production')
        self.assertEqual(event.reason, 'Trip:dispatcher_cancel_trip')
        self.assertEqual(event.event_type, 'trip_changed')
        self.assertEqual(
            event.payload,
            {
                'action': 'dispatcher_cancel_trip',
                'trip_id': trip.id,
                'truck_id': self.truck.id,
                'excavator_id': self.excavator.id,
                'status': TripStatus.CANCELLED,
            },
        )
        self.assertIn('отменен', ' | '.join(self.messages_text(response)))

    def test_missing_reason_does_not_mutate_or_emit_side_effects(self):
        trip = self.create_trip()

        response = self.client.post(
            reverse('dispatcher_cancel_trip', args=[trip.id]),
            {'reason': '  '},
        )

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.cancelled_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.cancel_events().exists())
        self.assertIn(
            'Укажите причину отмены рейса.',
            self.messages_text(response),
        )

    def test_production_state_is_locked_before_trip_row(self):
        trip = self.create_trip()
        lock_order = []
        select_trip_for_update = Trip.objects.select_for_update

        def record_trip_lock(*args, **kwargs):
            lock_order.append('trip')
            return select_trip_for_update(*args, **kwargs)

        with (
            patch.object(
                dispatcher_trip_commands,
                'lock_production_state',
                side_effect=lambda: lock_order.append('production'),
            ),
            patch.object(
                Trip.objects,
                'select_for_update',
                side_effect=record_trip_lock,
            ),
        ):
            response = self.post_cancel(trip)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(lock_order[:2], ['production', 'trip'])

    def test_inactive_role_does_not_mutate_or_emit_side_effects(self):
        trip = self.create_trip()

        with patch.object(
            trips_views,
            'role_session_state',
            return_value={'is_active': False},
        ):
            response = self.post_cancel(trip)

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.cancelled_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.cancel_events().exists())
        self.assertIn(
            'Роль неактивна — доступен только просмотр.',
            self.messages_text(response),
        )

    def test_closed_dispatcher_shift_blocks_trip_mutation(self):
        trip = self.create_trip()
        self.shift.closed_at = timezone.now()
        self.shift.closed_by = self.dispatcher
        self.shift.save(update_fields=['closed_at', 'closed_by'])

        response = self.post_cancel(trip)

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.cancelled_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.cancel_events().exists())
        self.assertIn(
            'Смена горного диспетчера закрыта. Изменения на пульте недоступны.',
            self.messages_text(response),
        )

    def test_get_preserves_filters_and_does_not_mutate_trip(self):
        trip = self.create_trip()

        response = self.client.get(
            reverse('dispatcher_cancel_trip', args=[trip.id]),
            {'truck': 'TRIP-CANCEL-TRUCK'},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            f"{reverse('dispatcher_control')}?truck=TRIP-CANCEL-TRUCK",
        )
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.cancelled_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.cancel_events().exists())

    def test_completed_trip_without_selection_is_rejected_without_side_effects(self):
        trip = self.create_trip(status=TripStatus.COMPLETED)

        response = self.post_cancel(trip)

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertIsNone(trip.cancelled_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.cancel_events().exists())
        self.assertIn(
            'Выберите завершённый рейс из списка рейсов текущей смены.',
            self.messages_text(response),
        )

    def test_manager_role_keeps_original_role_home_redirect(self):
        trip = self.create_trip()
        manager_role = Role.objects.create(code='manager', name='Руководитель')
        self.access.role = manager_role
        self.access.save(update_fields=['role'])

        response = self.post_cancel(trip)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('role_home'))
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.cancel_events().exists())

    def test_complete_writes_full_contract_and_closes_free_bucket(self):
        trip = self.create_trip()
        used_at = timezone.now()
        acceptance = FreeBucketAcceptance.objects.create(
            client_acceptance_id='trip-complete-free-bucket',
            truck=self.truck,
            excavator=self.excavator,
            operator=self.dispatcher,
            loading_shift=self.shift,
            status=FreeBucketAcceptanceStatus.USED,
            occurred_at=used_at,
            received_at=used_at,
            accepted_at=used_at,
            used_at=used_at,
            used_trip=trip,
        )

        response = self.post_complete(
            trip,
            truck='TRIP-CANCEL-TRUCK',
            show_pending_assignments='1',
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            f"{reverse('dispatcher_control')}?"
            'truck=TRIP-CANCEL-TRUCK&show_pending_assignments=1',
        )
        trip.refresh_from_db()
        acceptance.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertIsNotNone(trip.completed_at)
        self.assertEqual(trip.completed_at, trip.unload_received_at)
        self.assertEqual(trip.unload_time_source, 'server_receipt')
        self.assertEqual(trip.driver, self.driver)
        self.assertEqual(trip.unloading_shift, self.driver_shift)
        self.assertEqual(acceptance.status, FreeBucketAcceptanceStatus.CLOSED)
        self.assertEqual(acceptance.closed_at, trip.completed_at)

        action = DispatcherActionLog.objects.get()
        self.assertEqual(action.actor, self.dispatcher)
        self.assertEqual(action.action_type, DispatcherActionType.COMPLETE_TRIP)
        self.assertEqual(action.trip, trip)
        self.assertEqual(action.reason, 'Подтверждено диспетчером')
        self.assertEqual(
            action.target_summary,
            f'{self.truck} -> {self.dump_point}',
        )

        event = self.complete_events().get(
            object_type='Trip',
            object_id=str(trip.id),
        )
        self.assertEqual(event.key, 'production')
        self.assertEqual(event.reason, 'Trip:dispatcher_complete_trip')
        self.assertEqual(event.event_type, 'trip_changed')
        self.assertEqual(
            event.payload,
            {
                'action': 'dispatcher_complete_trip',
                'trip_id': trip.id,
                'truck_id': self.truck.id,
                'excavator_id': self.excavator.id,
                'assigned_dump_point_id': self.dump_point.id,
                'actual_dump_point_id': self.dump_point.id,
                'status': TripStatus.COMPLETED,
            },
        )
        self.assertIn(
            'завершен служебно',
            ' | '.join(self.messages_text(response)),
        )

    def test_complete_requires_reason_before_any_trip_mutation(self):
        trip = self.create_trip()

        response = self.client.post(
            reverse('dispatcher_complete_trip', args=[trip.id]),
            {'reason': '  '},
        )

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.completed_at)
        self.assertIsNone(trip.driver_id)
        self.assertIsNone(trip.unloading_shift_id)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.complete_events().exists())
        self.assertIn(
            'Укажите причину служебного завершения рейса.',
            self.messages_text(response),
        )

    def test_complete_requires_open_shift_for_trip_truck(self):
        trip = self.create_trip()
        self.driver_shift.delete()

        response = self.post_complete(trip)

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.completed_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.complete_events().exists())
        self.assertIn(
            'Нельзя служебно завершить рейс: не найдена открытая смена по этому самосвалу.',
            self.messages_text(response),
        )

    def test_complete_locks_production_state_before_trip_row(self):
        trip = self.create_trip()
        lock_order = []
        select_trip_for_update = Trip.objects.select_for_update

        def record_trip_lock(*args, **kwargs):
            lock_order.append('trip')
            return select_trip_for_update(*args, **kwargs)

        with (
            patch.object(
                dispatcher_trip_commands,
                'lock_production_state',
                side_effect=lambda: lock_order.append('production'),
            ),
            patch.object(
                Trip.objects,
                'select_for_update',
                side_effect=record_trip_lock,
            ),
        ):
            response = self.post_complete(trip)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(lock_order[:2], ['production', 'trip'])

    def test_inactive_role_blocks_service_completion(self):
        trip = self.create_trip()

        with patch.object(
            trips_views,
            'role_session_state',
            return_value={'is_active': False},
        ):
            response = self.post_complete(trip)

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.completed_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.complete_events().exists())
        self.assertIn(
            'Роль неактивна — доступен только просмотр.',
            self.messages_text(response),
        )

    def test_closed_dispatcher_shift_blocks_service_completion(self):
        trip = self.create_trip()
        self.shift.closed_at = timezone.now()
        self.shift.closed_by = self.dispatcher
        self.shift.save(update_fields=['closed_at', 'closed_by'])

        response = self.post_complete(trip)

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.completed_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.complete_events().exists())
        self.assertIn(
            'Смена горного диспетчера закрыта. Изменения на пульте недоступны.',
            self.messages_text(response),
        )

    def test_complete_get_preserves_filters_without_mutation(self):
        trip = self.create_trip()

        response = self.client.get(
            reverse('dispatcher_complete_trip', args=[trip.id]),
            {'truck': 'TRIP-CANCEL-TRUCK'},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            f"{reverse('dispatcher_control')}?truck=TRIP-CANCEL-TRUCK",
        )
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.completed_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.complete_events().exists())

    def test_complete_rejects_terminal_trip_with_original_message(self):
        trip = self.create_trip(status=TripStatus.COMPLETED)

        response = self.post_complete(trip)

        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertIsNone(trip.completed_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.complete_events().exists())
        self.assertIn(
            'Активный рейс для служебного завершения не найден.',
            self.messages_text(response),
        )

    def test_manager_role_cannot_service_complete_trip(self):
        trip = self.create_trip()
        manager_role = Role.objects.create(code='manager', name='Руководитель')
        self.access.role = manager_role
        self.access.save(update_fields=['role'])

        response = self.post_complete(trip)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('role_home'))
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.completed_at)
        self.assertFalse(DispatcherActionLog.objects.exists())
        self.assertFalse(self.complete_events().exists())

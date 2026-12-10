import json
import inspect
from unittest.mock import patch

from django.http import JsonResponse
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from assignments.models import (
    AssignmentStatus,
    ExcavatorPlacement,
    HaulAssignment,
    HaulAssignmentAction,
)
from assignments.complex_transfer import open_complex_transfers
from assignments.services import projected_haul_assignments
from references.models import DumpPoint, Equipment, EquipmentType, LoadingPoint, RockType
from shifts.models import EmployeeShift, ShiftClientAction
from users.models import Employee, EmployeeAccess, Role

from . import dispatcher_topology_commands
from . import views as trips_views
from .models import DispatcherActionLog, Trip, TripStatus


class DispatcherTopologyCommandBoundaryTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_views_reexport_optimistic_state_parsers(self):
        self.assertIs(
            trips_views.required_assignment_state_id,
            dispatcher_topology_commands.required_assignment_state_id,
        )
        self.assertIs(
            trips_views.required_projected_assignment_states,
            dispatcher_topology_commands.required_projected_assignment_states,
        )

    def test_public_views_are_thin_topology_command_facades(self):
        move_source = inspect.getsource(trips_views.dispatcher_move_excavator_view)
        assign_source = inspect.getsource(trips_views.dispatcher_assign_truck_view)

        self.assertIn('_execute_dispatcher_move_excavator(', move_source)
        self.assertIn('_execute_dispatcher_assign_truck(', assign_source)
        for source in (move_source, assign_source):
            self.assertNotIn('Equipment.objects', source)
            self.assertNotIn('schedule_haul_', source)
            self.assertIn('lock_mutation_access=lock_dispatcher_mutation_access', source)
            self.assertIn('action_logger=log_dispatcher_action', source)
            self.assertIn('equipment_label=equipment_short_name', source)

    def test_public_views_keep_post_guard_before_command_execution(self):
        request = self.factory.get('/dispatcher/control/excavator/move/')
        with patch.object(trips_views, '_execute_dispatcher_move_excavator') as execute:
            response = trips_views.dispatcher_move_excavator_view(request)
        self.assertEqual(response.status_code, 405)
        execute.assert_not_called()

        request = self.factory.get('/dispatcher/control/truck/assign/')
        with patch.object(trips_views, '_execute_dispatcher_assign_truck') as execute:
            response = trips_views.dispatcher_assign_truck_view(request)
        self.assertEqual(response.status_code, 405)
        execute.assert_not_called()


class DispatcherTopologyFacadeDelegationTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def assert_facade_dependencies(self, execute, request):
        execute.assert_called_once_with(
            request,
            lock_mutation_access=trips_views.lock_dispatcher_mutation_access,
            action_logger=trips_views.log_dispatcher_action,
            equipment_label=trips_views.equipment_short_name,
        )

    def test_move_facade_injects_views_patch_seams(self):
        request = self.factory.post('/dispatcher/control/excavator/move/')
        expected = JsonResponse({'ok': True})
        with patch.object(
            trips_views,
            '_execute_dispatcher_move_excavator',
            return_value=expected,
        ) as execute:
            response = trips_views.dispatcher_move_excavator_view(request)

        self.assertIs(response, expected)
        self.assert_facade_dependencies(execute, request)

    def test_assign_facade_injects_views_patch_seams(self):
        request = self.factory.post('/dispatcher/control/truck/assign/')
        expected = JsonResponse({'ok': True})
        with patch.object(
            trips_views,
            '_execute_dispatcher_assign_truck',
            return_value=expected,
        ) as execute:
            response = trips_views.dispatcher_assign_truck_view(request)

        self.assertIs(response, expected)
        self.assert_facade_dependencies(execute, request)


class DispatcherMoveExcavatorCommandTests(TestCase):
    def setUp(self):
        role = Role.objects.create(code='dispatcher', name='Диспетчер')
        self.dispatcher = Employee.objects.create(
            full_name='Диспетчер команды расстановки',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        access = EmployeeAccess.objects.create(
            employee=self.dispatcher,
            role=role,
            access_code='TOPOLOGY-COMMAND',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        EmployeeShift.objects.create(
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
            garage_number='TOPOLOGY-TRUCK',
        )
        self.excavator = Equipment.objects.create(
            equipment_type=excavator_type,
            garage_number='TOPOLOGY-EXCAVATOR',
        )
        self.rock = RockType.objects.create(name='Сульфидная руда')
        self.dump = DumpPoint.objects.create(name='ККД')
        self.placement = ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            changed_by=self.dispatcher,
            loading_horizon='135', loading_block='1',
            work_rock_type=self.rock, work_dump_point=self.dump,
        )
        self.assignment = HaulAssignment.objects.create(
            truck=self.truck,
            excavator=self.excavator,
            assigned_by=self.dispatcher,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        session = self.client.session
        session['employee_access_id'] = access.id
        session.save()

    def test_move_to_garage_is_atomic_and_idempotent(self):
        payload = {
            'excavator_id': self.excavator.id,
            'zone': ExcavatorPlacement.Zone.INACTIVE,
            'expected_zone': ExcavatorPlacement.Zone.ACTIVE,
            'expected_assignment_states': {
                str(self.truck.id): self.assignment.id,
            },
            'client_action_id': 'move-excavator-to-garage',
        }

        first_response = self.client.post(
            reverse('dispatcher_move_excavator'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        repeated_response = self.client.post(
            reverse('dispatcher_move_excavator'),
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(repeated_response.status_code, 200)
        first_payload = first_response.json()
        repeated_payload = repeated_response.json()
        self.assertEqual(first_payload['scheduled'], 1)
        self.assertEqual(
            repeated_payload['assignment_state_ids'],
            first_payload['assignment_state_ids'],
        )
        self.assertTrue(repeated_payload['deduplicated'])
        self.placement.refresh_from_db()
        self.assertEqual(self.placement.zone, ExcavatorPlacement.Zone.INACTIVE)
        self.assertEqual(
            HaulAssignment.objects.filter(
                truck=self.truck,
                action=HaulAssignmentAction.RELEASE,
                status=AssignmentStatus.PENDING,
                ended_at__isnull=True,
            ).count(),
            1,
        )
        self.assertEqual(DispatcherActionLog.objects.count(), 1)
        self.assertEqual(
            ShiftClientAction.objects.filter(
                employee=self.dispatcher,
                action_type='dispatcher_move_excavator',
                client_action_id='move-excavator-to-garage',
            ).count(),
            1,
        )

    def post_assignment(self, action, **payload):
        return self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({'action': action, 'client_action_id': action, **payload}),
            content_type='application/json',
        )

    def make_target(self, number, *, ready=True):
        target = Equipment.objects.create(equipment_type=self.excavator.equipment_type, garage_number=number)
        ExcavatorPlacement.objects.create(
            excavator=target, zone=ExcavatorPlacement.Zone.ACTIVE,
            **({'loading_horizon': '135', 'loading_block': '1',
                'work_rock_type': self.rock, 'work_dump_point': self.dump} if ready else {}),
        )
        return target

    def transfer_to(self, target, assignments):
        return self.post_assignment(
            'transfer_complex', excavator_id=self.excavator.id, target_excavator_id=target.id,
            expected_assignment_states={str(item.truck_id): item.pk for item in assignments},
        )

    def test_unconfigured_complex_warns_and_blocks_new_assignments_until_ready(self):
        target = self.make_target('ОРС-40', ready=False)
        dashboard = self.client.get(reverse('dispatcher_control'))
        self.assertContains(dashboard, 'Экскаватор недоступен водителям')
        blocked_card = next(
            card for card in dashboard.context['dispatcher_dashboard']['complex_zones']
            if card.get('equipment_card_id') == str(target.pk)
        )
        self.assertEqual(blocked_card['loading_settings_warning'], 'горизонт, блок, порода, точка разгрузки')

        command = {'truck_id': self.truck.pk, 'excavator_id': target.pk,
                   'expected_assignment_state_id': self.assignment.pk}
        single = self.post_assignment('assign', **command)
        batch = self.transfer_to(target, [self.assignment])
        for response in (single, batch):
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()['code'], 'loading_settings_required')
        self.assertEqual(projected_haul_assignments()[self.truck.pk].excavator_id, self.excavator.pk)
        self.assertFalse(HaulAssignment.objects.filter(excavator=target).exists())

        ExcavatorPlacement.objects.filter(excavator=target).update(
            loading_point_ref=LoadingPoint.objects.create(name='Буфер'),
            work_rock_type=self.rock, work_dump_point=self.dump,
        )
        dashboard = self.client.get(reverse('dispatcher_control'))
        self.assertNotContains(dashboard, 'Экскаватор недоступен водителям')
        single = self.post_assignment('assign', **command)
        self.assertEqual(single.status_code, 200, single.content)

    def test_transfer_and_restore_leave_active_trip_and_later_assignments_intact(self):
        target = self.make_target('2')
        other = self.make_target('3')
        second_truck = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='TRUCK-2')
        second_assignment = HaulAssignment.objects.create(
            truck=second_truck, excavator=self.excavator, status=AssignmentStatus.ACCEPTED,
        )
        dump = DumpPoint.objects.create(name='Отвал')
        rock = RockType.objects.create(name='Скальная', density='2.6')
        trip = Trip.objects.create(
            truck=self.truck, excavator=self.excavator, dump_point=dump, rock_type=rock,
            status=TripStatus.LOADED_WAITING_UNLOAD, loaded_at=timezone.now(),
        )
        response = self.transfer_to(target, [self.assignment, second_assignment])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['moved'], 2)
        repeated = self.transfer_to(target, [self.assignment, second_assignment])
        self.assertTrue(repeated.json()['deduplicated'])
        before = projected_haul_assignments()
        self.assertEqual({item.excavator_id for item in before.values()}, {target.pk})
        snapshot = open_complex_transfers([self.excavator.pk]).get()
        response = self.post_assignment(
            'assign', truck_id=second_truck.id, excavator_id=other.id,
            expected_assignment_state_id=before[second_truck.id].id,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.placement.work_rock_type = None
        self.placement.save(update_fields=['work_rock_type'])
        blocked = self.post_assignment('restore_complex', excavator_id=self.excavator.id, transfer_id=snapshot.id)
        self.assertEqual(blocked.json()['code'], 'loading_settings_required')
        self.assertTrue(open_complex_transfers([self.excavator.pk]).exists())

        self.placement.work_rock_type = self.rock
        self.placement.save(update_fields=['work_rock_type'])
        response = self.post_assignment('restore_complex', excavator_id=self.excavator.id, transfer_id=snapshot.id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['moved'], 1)
        self.assertFalse(open_complex_transfers([self.excavator.pk]).exists())
        after = projected_haul_assignments()
        self.assertEqual(after[self.truck.pk].excavator_id, self.excavator.pk)
        self.assertEqual(after[second_truck.pk].excavator_id, other.pk)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.excavator_id, self.excavator.pk)
        self.assertEqual(trip.dump_point_id, dump.pk)

    def test_new_assignment_permanently_invalidates_restore(self):
        target = self.make_target('2')
        stale = self.transfer_to(target, [])
        self.assertEqual(stale.status_code, 409)
        response = self.post_assignment(
            'transfer_complex', excavator_id=self.excavator.pk, target_excavator_id=target.pk,
            expected_assignment_states={str(self.truck.pk): self.assignment.pk}, client_action_id='retry-fresh',
        )
        self.assertEqual(response.status_code, 200, response.content)
        snapshot = open_complex_transfers([self.excavator.pk]).get()
        new_truck = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='TRUCK-2')
        response = self.post_assignment(
            'assign', truck_id=new_truck.id, excavator_id=self.excavator.id,
            expected_assignment_state_id=0,
        )
        self.assertEqual(response.status_code, 200, response.content)
        response = self.post_assignment(
            'release', truck_id=new_truck.id, expected_assignment_state_id=response.json()['assignment_state_id'],
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(open_complex_transfers([self.excavator.pk]).exists())
        response = self.post_assignment('restore_complex', excavator_id=self.excavator.id, transfer_id=snapshot.id)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(projected_haul_assignments()[self.truck.pk].excavator_id, target.pk)

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from assignments.models import AssignmentStatus, CrewPlan, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment
from assignments.services import (
    _bulk_create_published_plan_assignments, get_active_equipment_assignment, get_field_assignment,
    production_work_date, work_assignment_state,
)
from references.models import Equipment, EquipmentModel, EquipmentType
from users.models import Employee, EmployeeAccess, PersonnelPosition, ProductionSpecialization, Role

from .models import EmployeeShift
from .services import open_driver_shift, open_driver_shift_from_device


class PairedCrewTests(TestCase):
    def crew(self, code='driver'):
        self.role = Role.objects.create(code=code, name=code)
        app_role = Role.objects.create(code='driver', name='Водитель') if code == 'crew_tractor' else self.role
        kind = EquipmentType.objects.create(name={'driver': 'Самосвал', 'crew_tractor': 'Тягач'}.get(code, 'Экскаватор'))
        model = EquipmentModel.objects.create(equipment_type=kind, name=kind.name, fuel_capacity_limit_l=2000)
        self.machine = Equipment.objects.create(equipment_type=kind, model=model, garage_number='40')
        self.people = []
        self.clients = []
        for i, name in enumerate(['Основной', 'Второй', 'Посторонний']):
            person = Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE)
            access = EmployeeAccess.objects.create(employee=person, role=app_role, access_code=str(2310+i),
                                                   status=EmployeeAccess.Status.ACTIVATED, is_active=True)
            client = Client()
            session = client.session
            session['employee_access_id'] = access.pk
            session.save()
            self.people.append(person)
            self.clients.append(client)
        self.main, self.second, self.other = self.people
        self.plan = CrewPlan.objects.create(work_date=production_work_date(), role=self.role,
                                            status=CrewPlanStatus.PUBLISHED, published_at=timezone.now())
        self.slot = CrewPlanSlot.objects.create(plan=self.plan, equipment=self.machine, shift_type='day',
                                                employee=self.main, secondary_employee=self.second)
        _bulk_create_published_plan_assignments([EquipmentAssignment(
            employee=self.main, role=self.role, equipment=self.machine, shift_type='day',
            assigned_by=self.main, status=AssignmentStatus.ACCEPTED, accepted_at=timezone.now(),
            source_kind=EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN, source_crew_plan_slot=self.slot,
        )])

    def start(self, person, key, assignment=None):
        return open_driver_shift(
            employee=person, work_assignment=assignment or get_field_assignment(person, 'driver'),
            readings=dict(start_fuel=Decimal(100), start_mileage=Decimal(20), start_engine_hours=Decimal(10)),
            client_action_id=key,
        )

    def test_tractor_uses_personal_driver_access_and_only_one_active_seat(self):
        self.crew('crew_tractor')
        for client in self.clients[:2]:
            state = client.get(reverse('driver_start_assignment')).json()
            self.assertEqual((state['truck_id'], state['shift_type'], state['state'], state['crew_slot_id']),
                             (self.machine.pk, 'day', 'assigned', self.slot.pk))
        self.assertIsNone(get_field_assignment(self.other, 'driver'))
        self.assertIsNone(get_field_assignment(self.main, 'excavator_operator'))
        with self.assertRaisesMessage(ValidationError, 'при наличии связи'):
            open_driver_shift_from_device(employee=self.second, equipment=self.machine, shift_type='day',
                                          readings={}, opened_at=timezone.now(), client_action_id='local')
        shift, created = self.start(self.second, 'tractor-partner')
        self.assertTrue(created)
        self.assertEqual(shift.workplace_code, 'driver')
        with self.assertRaises(ValidationError):
            self.start(self.main, 'tractor-primary')
        self.assertEqual(EmployeeShift.objects.get(closed_at=None), shift)

    def test_tractor_does_not_grant_driver_access_or_follow_another_equipment_type(self):
        self.crew('crew_tractor')
        self.second.accesses.update(is_active=False)
        self.assertEqual(work_assignment_state(self.second, get_field_assignment(self.second, 'driver')),
                         'access_inactive')
        with self.assertRaises(ValidationError):
            self.start(self.second, 'unauthorized-tractor')
        self.assertFalse(EmployeeShift.objects.exists())
        self.machine.equipment_type = EquipmentType.objects.create(name='КДМ')
        self.machine.save(update_fields=['equipment_type'])
        self.assertIsNone(get_field_assignment(self.main, 'driver'))
        self.assertIsNone(get_field_assignment(self.second, 'driver'))

    def test_tractor_device_start_requires_matching_published_assignment(self):
        from core.offline_sync import OfflineEventProblem, _process_driver_shift_opened

        self.crew('crew_tractor')
        self.slot.secondary_employee = None
        self.slot.save(update_fields=['secondary_employee'])
        now = timezone.now()
        event = dict(event_id='tractor-local', equipment_id=self.machine.pk, occurred_at=now,
                     device_occurred_at=now, received_at=now,
                     payload=dict(local_shift_id='tractor-local', start_fuel='100', start_mileage='20',
                                  start_engine_hours='10', shift_type='night'))
        with self.assertRaises(OfflineEventProblem):
            _process_driver_shift_opened(self.other.accesses.get(), event)
        self.assertFalse(EmployeeShift.objects.exists())
        _process_driver_shift_opened(self.main.accesses.get(), event)
        shift = EmployeeShift.objects.get(closed_at=None)
        self.assertEqual((shift.employee_id, shift.equipment_id, shift.shift_type), (self.main.pk, self.machine.pk, 'day'))

    def test_driver_both_orders_and_replay(self):
        self.crew()
        self.assertIsNone(get_active_equipment_assignment(self.second))
        for client in self.clients[:2]:
            state = client.get(reverse('driver_start_assignment')).json()
            self.assertEqual(state['crew_slot_id'], self.slot.pk)
            self.assertEqual(state['truck_id'], self.machine.pk)
        for i in [1, 0]:
            winner, observer = self.people[i], self.people[1-i]
            key = 'winner-' + str(i)
            shift, created = self.start(winner, key)
            self.assertTrue(created)
            self.assertEqual(shift.employee, winner)
            self.assertFalse(self.start(winner, key)[1])
            for attempt in [key, 'another']:
                with self.assertRaises(ValidationError):
                    self.start(observer, attempt)
            self.assertEqual(work_assignment_state(observer, get_field_assignment(observer, 'driver')),
                             'assignment_conflict')
            self.assertEqual(EmployeeShift.objects.get(closed_at=None), shift)
            shift.closed_at = timezone.now()
            shift.save(update_fields=['closed_at'])

    def test_republication_and_offline_cannot_displace(self):
        self.crew()
        old = get_field_assignment(self.second, 'driver')
        with self.assertRaises(ValidationError):
            self.start(self.other, 'spoof', old)
        winner, _ = self.start(self.main, 'first')
        self.plan.status = CrewPlanStatus.SUPERSEDED
        self.plan.save()
        self.assertIsNone(get_field_assignment(self.second, 'driver'))
        with self.assertRaises(ValidationError):
            self.start(self.second, 'stale', old)
        with self.assertRaises(ValidationError):
            open_driver_shift_from_device(employee=self.second, equipment=self.machine, shift_type='day',
                                          readings={}, opened_at=timezone.now(), client_action_id='late')
        self.assertEqual(EmployeeShift.objects.get(closed_at=None), winner)

    def test_new_revision_changes_only_partner(self):
        self.crew()
        old = get_field_assignment(self.second, 'driver')
        next_plan = CrewPlan.objects.create(work_date=self.plan.work_date, role=self.role, revision=2)
        slot = CrewPlanSlot.objects.create(plan=next_plan, equipment=self.machine, shift_type='day',
                                           employee=self.main, secondary_employee=self.other)
        self.assertIsNone(get_field_assignment(self.other, 'driver'))
        self.plan.status = CrewPlanStatus.SUPERSEDED
        self.plan.save()
        next_plan.status = CrewPlanStatus.PUBLISHED
        next_plan.published_at = timezone.now()
        next_plan.save()
        self.assertIsNone(get_field_assignment(self.second, 'driver'))
        self.assertEqual(get_field_assignment(self.other, 'driver').crew_slot_id, slot.pk)
        with self.assertRaises(ValidationError):
            self.start(self.second, 'old', old)
        self.assertEqual(self.start(self.other, 'new')[0].employee, self.other)

    def test_pair_requires_online_start_and_personal_access(self):
        self.crew()
        for employee in (self.main, self.second):
            with self.assertRaisesMessage(ValidationError, 'при наличии связи'):
                open_driver_shift_from_device(employee=employee, equipment=self.machine, shift_type='day',
                                              readings={}, opened_at=timezone.now(), client_action_id='local')
        self.second.accesses.update(is_active=False)
        with self.assertRaises(ValidationError):
            self.start(self.second, 'disabled')
        self.assertFalse(EmployeeShift.objects.exists())

    def test_retired_assignment_cannot_keep_a_shared_machine(self):
        self.crew()
        EquipmentAssignment.objects.update(ended_at=timezone.now())
        self.assertIsNone(get_field_assignment(self.second, 'driver'))
        self.assertIsNone(get_field_assignment(self.main, 'driver'))

    def test_driver_screen(self):
        self.crew()
        response = self.clients[1].get('/driver/shift/')
        self.assertContains(response, 'data-crew-slot="%s"' % self.slot.pk)
        self.clients[1].post('/driver/shift/', dict(crew_slot_id=self.slot.pk, start_fuel=100,
                             start_mileage=20, start_engine_hours=10, client_action_id='web'))
        self.assertEqual(EmployeeShift.objects.get().employee, self.second)
        screen = self.clients[0].get('/driver/shift/')
        self.assertContains(screen, 'Смену ведёт с')
        self.assertContains(screen, '<strong>Второй</strong>')
        self.assertNotContains(screen, 'data-driver-shift-open-button')

    def test_excavator_start(self):
        self.crew('excavator_operator')
        self.second.personnel_position = PersonnelPosition.objects.first()
        self.second.base_specialization = ProductionSpecialization.objects.get(code='assistant_excavator_operator')
        self.second.save()
        url = reverse('excavator_shift_action')
        for i in [1, 0]:
            response = self.clients[i].post(url, dict(action='open', client_action_id='exc'+str(i),
                crew_slot_id=self.slot.pk, excavator_id=self.machine.pk, fuel='90', engine_hours='120'),
                content_type='application/json')
            self.assertEqual(response.status_code, 200 if i else 409, response.content[:350])
        self.assertEqual(EmployeeShift.objects.get().employee, self.second)
        screen = self.clients[0].get(reverse('excavator_work'))
        self.assertContains(screen, 'Смену ведёт с')
        self.assertContains(screen, '<strong>Второй</strong>')
        self.assertContains(screen, 'data-eo-shift-server-blocked="true"')

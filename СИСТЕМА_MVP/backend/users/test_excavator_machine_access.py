from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from assignments.models import AssignmentStatus, EquipmentAssignment, HaulAssignment
from assignments.test_work_assignments import WorkAssignmentFixtureMixin
from references.models import DumpPoint, Equipment, RockType, TruckCapacityRule
from shifts.models import EmployeeShift
from trips.models import Trip

from .excavator_machine_access import machine_access_queryset, set_machine_access
from .models import ContractorOrganization, Role
from .work_profiles import eligible_employee_ids_for_work_role


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class ExcavatorMachineAccessTests(WorkAssignmentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        company = ContractorOrganization.objects.create(name='Подрядчик ТМС')
        self.machine = self.create_machine('ТМС 528', company)
        self.other_machine = self.create_machine('ТМС-530', company)
        admin_role = Role.objects.create(code='admin', name='Системный администратор')
        self.admin = self.create_employee_with_access('Ответственный', admin_role, '981234')
        self.admin_client = self.authenticated_client(self.admin, admin_role)

    def create_machine(self, number, company):
        return Equipment.objects.create(
            garage_number=number, equipment_type=self.excavator_type, model=self.excavator_model,
            is_own=False, contractor_organization=company,
        )

    def issue(self, machine):
        url = reverse('machine_excavator_manage', args=[machine.pk])
        response = self.admin_client.post(url, {'action': 'issue'})
        self.assertEqual(response.status_code, 200)
        pin = response.context['pin']
        self.assertContains(response, pin)
        self.assertNotContains(self.admin_client.get(url), pin)
        return pin

    def open_shift(self, client, action_id, **payload):
        return client.post(reverse('excavator_shift_action'), {
            'action': 'open', 'fuel': '480', 'engine_hours': '80',
            'client_action_id': action_id, **payload,
        }, content_type='application/json')

    def test_machine_login_open_load_close_without_personnel_assignment(self):
        pin = self.issue(self.machine)
        access = machine_access_queryset(self.machine).get()
        crew = Client()
        login = reverse('machine_excavator_login', args=['528'])
        self.assertContains(crew.get(login), 'ТМС 528')
        self.assertRedirects(crew.post(login, {'pin': pin}), reverse('excavator_work'))
        self.assertNotEqual(access.access_code, pin)
        self.assertFalse(access.employee.phone)
        self.assertNotIn(access.employee_id, eligible_employee_ids_for_work_role('excavator_operator'))
        self.assertFalse(EquipmentAssignment.objects.filter(employee=access.employee).exists())
        self.assertNotContains(self.admin_client.get(reverse('system_admin_employees')), 'ТМС 528')

        self.assertContains(crew.get(reverse('excavator_work')), 'ТМС 528')
        with patch('users.excavator_machine_access.production_shift_context') as shift_context:
            shift_context.return_value.shift_type = 'night'
            opened = self.open_shift(crew, 'tms528-open', excavator_id=self.other_machine.pk, shift_type='day')
        self.assertEqual(opened.status_code, 200, opened.content)
        shift = EmployeeShift.objects.get(pk=opened.json()['shift_id'])
        self.assertEqual((shift.equipment, shift.shift_type), (self.machine, 'night'))

        rock = RockType.objects.create(name='Руда', density='2.5', loosening_factor='1')
        dump = DumpPoint.objects.create(name='ККД')
        TruckCapacityRule.objects.create(equipment_model=self.truck_model, rock_type=rock, volume_m3='51.25')
        assignment = HaulAssignment.objects.create(
            truck=self.truck_1, excavator=self.machine, status=AssignmentStatus.ACCEPTED,
            assigned_by=self.admin,
        )
        EmployeeShift.objects.create(
            employee=self.driver, equipment=self.truck_1, opened_at=timezone.now(),
            shift_type='night', workplace_code='driver',
        )
        load = crew.post(reverse('excavator_truck_loaded'), {
            'client_action_id': 'tms528-load', 'truck_id': self.truck_1.pk,
            'assignment_id': assignment.pk, 'rock_type_id': rock.pk, 'dump_point_id': dump.pk,
            'loading_horizon': '125', 'loading_block': '4',
        }, content_type='application/json')
        self.assertEqual(load.status_code, 200, load.content)
        trip = Trip.objects.get(pk=load.json()['trip_id'])
        self.assertEqual((trip.excavator, trip.loading_shift, trip.volume_m3), (self.machine, shift, Decimal('51.25')))
        closed = crew.post(reverse('excavator_shift_action'), {
            'action': 'close', 'shift_id': shift.pk, 'client_action_id': 'tms528-close',
            'fuel': '460', 'engine_hours': '81',
        }, content_type='application/json')
        self.assertEqual(closed.status_code, 200, closed.content)
        shift.refresh_from_db()
        self.assertIsNotNone(shift.closed_at)
        self.assertFalse(EquipmentAssignment.objects.filter(employee=access.employee).exists())

    def test_pin_isolated_by_machine_and_reset_revokes_active_session(self):
        with patch('users.excavator_machine_access.secrets.randbelow', side_effect=[12983572, 72549831, 83492516]):
            first_pin = self.issue(self.machine)
            other_pin = self.issue(self.other_machine)
            first = Client()
            other = Client()
            login = reverse('machine_excavator_login', args=['528'])
            self.assertEqual(first.post(login, {'pin': other_pin}).status_code, 400)
            self.assertRedirects(first.post(login, {'pin': first_pin}), reverse('excavator_work'))
            earlier_shift = self.open_shift(first, 'tms528-before-pin-reset').json()['shift_id']
            self.assertRedirects(other.post(reverse('machine_excavator_login', args=['530']), {
                'pin': other_pin,
            }), reverse('excavator_work'))
            new_pin = self.issue(self.machine)
        self.assertEqual(self.open_shift(first, 'stale-login').status_code, 409)
        self.assertEqual(first.post(login, {'pin': first_pin}).status_code, 400)
        self.assertRedirects(first.post(login, {'pin': new_pin}), reverse('excavator_work'))
        self.assertEqual(first.get(reverse('excavator_work')).context['open_shift'].pk, earlier_shift)
        opened = self.open_shift(other, 'tms530-open')
        self.assertEqual(opened.status_code, 200, opened.content)
        self.assertEqual(opened.json()['equipment_id'], self.other_machine.pk)

    def test_guesses_are_limited_and_only_admin_can_issue(self):
        pin = set_machine_access(self.machine, enabled=True)
        crew = Client()
        url = reverse('machine_excavator_login', args=['528'])
        issue = reverse('machine_excavator_manage', args=[self.machine.pk])
        self.assertEqual(crew.post(issue, {'action': 'issue'}).status_code, 404)
        wrong = '12345678' if pin != '12345678' else '87654321'
        for _ in range(5):
            self.assertEqual(crew.post(url, {'pin': wrong}).status_code, 400)
        self.assertEqual(Client().post(url, {'pin': pin}).status_code, 429)

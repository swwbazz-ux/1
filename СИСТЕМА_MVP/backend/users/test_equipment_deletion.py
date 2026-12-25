from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from assignments.models import ExcavatorPlacement
from assignments.test_work_assignments import WorkAssignmentFixtureMixin
from references.models import Equipment
from shifts.models import EmployeeShift

from .excavator_machine_access import change_machine_pins
from .models import AdminActionLog, ContractorOrganization, Role


class ExcavatorDeletionTests(WorkAssignmentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        admin_role = Role.objects.create(code='admin', name='Системный администратор')
        self.admin = self.create_employee_with_access('Администратор справочника', admin_role, '734195')
        self.admin_client = self.authenticated_client(self.admin, admin_role)
        self.catalog = reverse('system_admin_reference_detail', args=['equipment'])
        self.machine = self.excavator_1

    def card(self, machine):
        return f'{self.catalog}?edit={machine.pk}'

    def action(self, machine, action='delete_equipment', *, client=None, url=None, follow=False):
        return (client or self.admin_client).post(
            url or self.card(machine),
            {'action': action, 'record_id': str(machine.pk)},
            follow=follow,
        )

    def test_equipment_registration_number_is_independent_searchable_and_optional(self):
        machine = self.machine
        params = {
            'record_id': machine.pk, 'garage_number': machine.garage_number,
            'equipment_type': machine.equipment_type_id, 'model': machine.model_id or '',
            'vin': 'SERIAL-001', 'is_own': 'on', 'is_active': 'on',
        }
        plate = '0031ХА27'
        response = self.admin_client.post(self.card(machine), dict(params, registration_number=plate))
        self.assertEqual(response.status_code, 302)
        machine.refresh_from_db()
        self.assertEqual(machine.registration_number, plate)
        self.assertEqual(machine.vin, params['vin'])
        self.assertEqual(machine.garage_number, params['garage_number'])
        self.assertContains(self.admin_client.get(self.card(machine)), f'value="{plate}"')
        self.assertContains(self.admin_client.get(self.catalog, {'q': plate}), plate)
        # Старая форма без нового поля не должна стирать номер.
        self.admin_client.post(self.card(machine), params)
        machine.refresh_from_db()
        self.assertEqual(machine.registration_number, plate)
        self.admin_client.post(self.card(machine), dict(params, registration_number=''))
        machine.refresh_from_db()
        self.assertEqual(machine.registration_number, '')

    def test_repair_is_independent_of_disabling_and_preserved_on_card_save(self):
        for machine in (self.machine, self.truck_1):
            with self.subTest(machine=machine):
                self.assertContains(self.admin_client.get(self.card(machine)), 'value="start_repair"')
                self.assertEqual(self.action(machine, 'start_repair', client=Client()).status_code, 404)
                self.assertContains(self.action(machine, 'start_repair', follow=True), 'value="finish_repair"')
                self.assertEqual(self.action(machine, 'start_repair').status_code, 302)
                machine.refresh_from_db()
                self.assertTrue(machine.is_active and machine.is_in_repair)
                row = f'id="reference-record-{machine.pk}"'
                for state in ('active', 'repair'):
                    self.assertContains(self.admin_client.get(self.catalog + '?status=' + state), row)
                self.assertNotContains(self.admin_client.get(self.catalog + '?status=inactive'), row)
                result = self.admin_client.post(self.card(machine), {
                    'record_id': machine.pk, 'garage_number': machine.garage_number,
                    'equipment_type': machine.equipment_type_id, 'model': machine.model_id or '',
                    'is_own': 'on', 'is_active': 'on',
                })
                self.assertEqual(result.status_code, 302)
                machine.refresh_from_db()
                self.assertTrue(machine.is_in_repair)
                self.assertContains(self.action(machine, 'finish_repair', follow=True), 'value="start_repair"')
                machine.refresh_from_db()
                self.assertFalse(machine.is_in_repair)
                self.assertTrue(machine.is_active)
                self.assertNotContains(self.admin_client.get(self.catalog + '?status=repair'), row)
        self.assertEqual(AdminActionLog.objects.filter(action='Техника · ремонт').count(), 4)

    def test_repair_does_not_restore_disabled_or_archived_machines(self):
        self.action(self.truck_1, 'disable')
        self.action(self.machine)
        for machine in (self.truck_1, self.machine):
            self.assertEqual(self.action(machine, 'start_repair').status_code, 404)
            machine.refresh_from_db()
            self.assertFalse(machine.is_active or machine.is_in_repair)

    def test_machine_moves_to_archive_and_can_be_restored(self):
        machine = self.machine
        self.assertContains(self.admin_client.get(self.card(machine)), 'value="delete_equipment"')

        response = self.action(machine, url=self.card(machine) + '&status=active', follow=True)
        self.assertEqual(response.redirect_chain[0], (self.catalog, 302))
        self.assertContains(response, 'Экскаватор Э-01 убран из справочника.')
        self.assertNotContains(response, 'Экскаватор Э-01</h')
        machine.refresh_from_db()
        self.assertIsNotNone(machine.archived_at)
        self.assertFalse(machine.is_active)

        archived = self.admin_client.get(self.catalog + '?status=archived')
        self.assertContains(archived, f'id="reference-record-{machine.pk}"')
        self.assertNotContains(self.admin_client.get(self.catalog + '?status=inactive'), f'id="reference-record-{machine.pk}"')
        self.assertNotContains(response, f'id="reference-record-{machine.pk}"')
        log = AdminActionLog.objects.get(action='Экскаватор переведён в архив')
        self.assertEqual((log.actor, log.object_id, log.object_repr), (self.admin, str(machine.pk), str(machine)))
        self.assertRedirects(self.action(machine), self.catalog)
        self.assertEqual(AdminActionLog.objects.filter(action=log.action).count(), 1)

        self.assertRedirects(self.action(machine, 'enable'), self.card(machine) + '&status=archived')
        machine.refresh_from_db()
        self.assertFalse(machine.is_active)
        self.assertRedirects(self.action(machine, 'restore_equipment'), self.card(machine))
        machine.refresh_from_db()
        self.assertIsNone(machine.archived_at)
        self.assertFalse(machine.is_active)
        self.assertContains(self.admin_client.get(self.catalog), f'id="reference-record-{machine.pk}"')

    def test_linked_shifts_and_placement_survive_archival(self):
        machine = self.machine
        shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=machine, opened_at=timezone.now(), closed_at=timezone.now(),
            shift_type='day', workplace_code='excavator_operator',
        )
        placement = ExcavatorPlacement.objects.create(excavator=machine, zone=ExcavatorPlacement.Zone.ACTIVE)

        self.assertContains(self.admin_client.get(self.card(machine)), 'value="delete_equipment"')
        self.assertRedirects(self.action(machine), self.catalog)
        self.assertEqual(EmployeeShift.objects.get(pk=shift.pk).equipment_id, machine.pk)
        self.assertTrue(ExcavatorPlacement.objects.filter(pk=placement.pk, excavator=machine).exists())

    def test_archived_contractor_can_finish_current_shift_but_cannot_start_another(self):
        company = ContractorOrganization.objects.create(name='Испытания')
        machine = Equipment.objects.create(
            garage_number='ТМС-001', equipment_type=self.excavator_type, model=self.excavator_model,
            is_own=False, contractor_organization=company,
        )
        pins = change_machine_pins(machine, action='issue', shift_types=('day', 'night'))
        day_crew = Client()
        login_url = reverse('machine_excavator_login')
        work_url = reverse('excavator_work')
        action_url = reverse('excavator_shift_action')
        self.assertRedirects(day_crew.post(login_url, {'pin': pins['day']}), work_url)
        opened = day_crew.post(action_url, {
            'action': 'open', 'fuel': '480', 'engine_hours': '80', 'client_action_id': 'archive-open',
        }, content_type='application/json')
        self.assertEqual(opened.status_code, 200, opened.content)
        shift_id = opened.json()['shift_id']

        self.assertRedirects(self.action(machine), self.catalog)
        self.assertEqual(Client().post(login_url, {'pin': pins['night']}).status_code, 400)
        new_day_session = Client()
        self.assertRedirects(new_day_session.post(login_url, {'pin': pins['day']}), work_url)
        rejected = new_day_session.post(action_url, {
            'action': 'open', 'fuel': '480', 'engine_hours': '80', 'client_action_id': 'archive-reopen',
        }, content_type='application/json')
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()['code'], 'equipment_inactive')
        closed = new_day_session.post(action_url, {
            'action': 'close', 'shift_id': shift_id, 'fuel': '460', 'engine_hours': '81',
            'client_action_id': 'archive-close',
        }, content_type='application/json')
        self.assertEqual(closed.status_code, 200, closed.content)
        self.assertIsNotNone(EmployeeShift.objects.get(pk=shift_id).closed_at)
        self.assertEqual(Client().post(login_url, {'pin': pins['day']}).status_code, 400)

    def test_archival_is_restricted_to_excavators_and_active_administrators(self):
        self.assertNotContains(self.admin_client.get(self.card(self.truck_1)), 'value="delete_equipment"')
        self.assertEqual(self.action(self.truck_1).status_code, 404)
        self.assertEqual(self.action(self.machine, client=Client()).status_code, 404)
        operator = self.authenticated_client(self.operator, self.excavator_role)
        self.assertEqual(self.action(self.machine, client=operator).status_code, 404)
        self.assertIsNone(Equipment.objects.get(pk=self.machine.pk).archived_at)
        self.assertIsNone(Equipment.objects.get(pk=self.truck_1.pk).archived_at)

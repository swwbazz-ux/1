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

    def delete(self, machine, *, client=None, url=None, follow=False):
        return (client or self.admin_client).post(
            url or self.card(machine),
            {'action': 'delete_equipment', 'record_id': str(machine.pk)},
            follow=follow,
        )

    def test_unused_excavator_can_be_removed_and_audited(self):
        machine = self.machine
        machine.is_active = False
        machine.save(update_fields=['is_active'])

        self.assertContains(self.admin_client.get(self.card(machine)), 'value="delete_equipment"')
        self.assertTrue(Equipment.objects.filter(pk=machine.pk).exists())

        card_url = self.card(machine) + '&q=Э-01&status=inactive'
        response = self.delete(machine, url=card_url, follow=True)
        self.assertEqual(response.redirect_chain[0], (self.catalog + '?q=%D0%AD-01&status=inactive', 302))
        self.assertContains(response, 'Экскаватор Э-01 удалён из справочника.')
        self.assertFalse(Equipment.objects.filter(pk=machine.pk).exists())

        log = AdminActionLog.objects.get(action='Экскаватор удалён из справочника')
        self.assertEqual((log.actor, log.object_id, log.object_repr), (self.admin, str(machine.pk), str(machine)))

        self.assertRedirects(self.delete(machine), self.catalog)
        self.assertEqual(AdminActionLog.objects.filter(action=log.action).count(), 1)

    def test_shift_history_blocks_deletion_even_after_machine_is_disabled(self):
        machine = self.machine
        shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=machine, opened_at=timezone.now(), closed_at=timezone.now(),
            shift_type='day', workplace_code='excavator_operator',
        )
        machine.is_active = False
        machine.save(update_fields=['is_active'])

        card = self.admin_client.get(self.card(machine))
        blocker = f'Есть связанные записи — {EmployeeShift._meta.verbose_name_plural.lower()}'
        self.assertContains(card, blocker)
        self.assertContains(card, 'disabled aria-describedby="equipment-delete-blocker"')
        self.assertNotContains(card, 'value="delete_equipment"')
        result = self.delete(machine, follow=True)
        self.assertContains(result, blocker)
        self.assertEqual(result.redirect_chain[0], (self.card(machine) + '#equipment-actions', 302))
        self.assertEqual(EmployeeShift.objects.get(pk=shift.pk).equipment_id, machine.pk)
        self.assertTrue(Equipment.objects.filter(pk=machine.pk).exists())

    def test_placement_that_would_cascade_blocks_deletion(self):
        placement = ExcavatorPlacement.objects.create(excavator=self.machine, zone=ExcavatorPlacement.Zone.ACTIVE)
        blocker = f'Есть связанные записи — {ExcavatorPlacement._meta.verbose_name_plural.lower()}'
        self.assertContains(self.admin_client.get(self.card(self.machine)), blocker)
        self.assertContains(self.delete(self.machine, follow=True), blocker)
        self.assertTrue(ExcavatorPlacement.objects.filter(pk=placement.pk).exists())

    def test_contractor_with_active_pin_must_disable_it_before_deletion(self):
        company = ContractorOrganization.objects.create(name='Испытания')
        machine = Equipment.objects.create(
            garage_number='ТМС-001', equipment_type=self.excavator_type, is_own=False, contractor_organization=company,
        )
        change_machine_pins(machine, action='issue', shift_types=('day',))
        self.assertContains(self.admin_client.get(self.card(machine)), 'Для удаления сначала отключите действующие PIN')
        self.assertContains(self.delete(machine, follow=True), 'Для удаления сначала отключите действующие PIN')
        self.assertTrue(Equipment.objects.filter(pk=machine.pk).exists())

        change_machine_pins(machine, action='disable', shift_types=('day',))
        self.assertRedirects(self.delete(machine), self.catalog)
        self.assertFalse(Equipment.objects.filter(pk=machine.pk).exists())

    def test_deletion_is_restricted_to_excavators_and_active_administrators(self):
        self.assertNotContains(self.admin_client.get(self.card(self.truck_1)), 'value="delete_equipment"')
        self.assertEqual(self.delete(self.truck_1).status_code, 404)
        self.assertEqual(self.delete(self.machine, client=Client()).status_code, 404)
        operator = self.authenticated_client(self.operator, self.excavator_role)
        self.assertEqual(self.delete(self.machine, client=operator).status_code, 404)
        self.assertTrue(Equipment.objects.filter(pk=self.machine.pk).exists())
        self.assertTrue(Equipment.objects.filter(pk=self.truck_1.pk).exists())

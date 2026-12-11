from django.db.models.signals import pre_save
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from assignments.models import AssignmentStatus, EquipmentAssignment, WorkShiftType
from references.models import Equipment, EquipmentType

from .models import AdminActionLog, Employee, EmployeeAccess, Role, WorkSchedule


class EmployeeCardAssignmentRevisionTests(TestCase):
    def setUp(self):
        admin_role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        self.driver, _ = Role.objects.get_or_create(code='driver', defaults={'name': 'Водитель'})
        admin = Employee.objects.create(full_name='Тест Администратор', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin, role=admin_role, status=EmployeeAccess.Status.ACTIVATED, access_code='970001',
        )
        self.employee = Employee.objects.create(full_name='Тест Сотрудник', work_category='driver',
                                                phone='+79000006002', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(employee=self.employee, role=self.driver,
                                      status=EmployeeAccess.Status.ACTIVATED, access_code='970002')
        session = self.client.session
        session['employee_access_id'] = admin_access.pk
        session.save()
        truck_type, _ = EquipmentType.objects.get_or_create(name='Самосвал')
        self.truck = Equipment.objects.create(equipment_type=truck_type, garage_number='31')
        self.other = Equipment.objects.create(equipment_type=truck_type, garage_number='32')
        self.url = reverse('system_admin_employee_detail', args=(self.employee.pk,))

    def open_card(self):
        form = self.client.get(self.url).context['form']
        return {
            'full_name': self.employee.full_name, 'phone': self.employee.phone, 'work_category': 'driver',
            'work_schedule': '', 'brigade_number': '',
            **{name: form[name].value() or '' for name in ('schedule_revision', 'assignment_revision',
                                                           *form.assignment_fields)},
        }

    def assign(self, truck, *, status=AssignmentStatus.ACCEPTED):
        return EquipmentAssignment.objects.create(
            employee=self.employee, role=self.driver, shift_type=WorkShiftType.SHIFT_1,
            equipment=truck, status=status,
        )

    def test_schedule_save_preserves_assignment_accepted_after_card_opened(self):
        payload = self.open_card()
        current = self.assign(self.other)
        schedule = WorkSchedule.objects.get(code='schedule_12')
        response = self.client.post(self.url, {**payload, 'work_schedule': schedule.pk, 'brigade_number': '3'})
        self.assertRedirects(response, self.url)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.work_schedule_id, schedule.pk)
        current.refresh_from_db()
        self.assertIsNone(current.ended_at)
        self.assertEqual(current.status, AssignmentStatus.ACCEPTED)
        self.assertEqual(EquipmentAssignment.objects.filter(employee=self.employee).count(), 1)

    def test_stale_unchanged_controls_do_not_restore_previous_assignment(self):
        original = self.assign(self.truck)
        payload = self.open_card()
        original.ended_at = timezone.now()
        original.save(update_fields=['ended_at'])
        current = self.assign(self.other)
        self.assertRedirects(self.client.post(self.url, {**payload, 'comment': 'телефон проверен'}), self.url)
        current.refresh_from_db()
        self.assertIsNone(current.ended_at)
        self.assertEqual(EquipmentAssignment.objects.filter(employee=self.employee).count(), 2)

    def test_explicit_no_js_assignment_and_clear(self):
        payload = self.open_card()
        response = self.client.post(self.url, {**payload, 'assignment_role': self.driver.pk,
                                              'assignment_shift_type': WorkShiftType.SHIFT_1,
                                              'assignment_equipment': self.truck.pk})
        self.assertRedirects(response, self.url)
        assignment = EquipmentAssignment.objects.get(employee=self.employee, ended_at__isnull=True)
        self.assertEqual(assignment.equipment_id, self.truck.pk)
        payload = self.open_card()
        response = self.client.post(self.url, {**payload, 'assignment_shift_type': '', 'assignment_equipment': ''})
        self.assertRedirects(response, self.url)
        assignment.refresh_from_db()
        self.assertIsNotNone(assignment.ended_at)

    def test_pending_decision_blocks_competing_edit_and_remains_intact(self):
        payload = self.open_card()
        pending = self.assign(self.other, status=AssignmentStatus.PENDING)
        response = self.client.post(self.url, {**payload, 'comment': 'не сохранять',
                                              'assignment_role': self.driver.pk,
                                              'assignment_shift_type': WorkShiftType.SHIFT_1,
                                              'assignment_equipment': self.truck.pk})
        self.assertTrue(response.context['stale_employee_card'])
        self.assertContains(response, 'Рабочее назначение изменилось')
        pending.refresh_from_db()
        self.employee.refresh_from_db()
        self.assertIsNone(pending.ended_at)
        self.assertEqual(pending.status, AssignmentStatus.PENDING)
        self.assertEqual(self.employee.comment, '')

    def test_legacy_form_cannot_clear_new_assignment(self):
        payload = self.open_card()
        for field in ('schedule_revision', 'assignment_revision', 'work_schedule', 'brigade_number'):
            del payload[field]
        current = self.assign(self.other)
        self.assertContains(self.client.post(self.url, payload), 'Рабочее назначение изменилось')
        current.refresh_from_db()
        self.assertIsNone(current.ended_at)

    def test_long_rotation_rejected_before_profile_or_log_is_written(self):
        schedule = WorkSchedule.objects.create(code='long-name', name='А' * 128, brigade_count=2)
        response = self.client.post(self.url, {**self.open_card(), 'work_schedule': schedule.pk,
                                              'brigade_number': 1, 'comment': 'не сохранять'})
        self.assertContains(response, 'слишком длинное')
        self.employee.refresh_from_db()
        self.assertIsNone(self.employee.work_schedule_id)
        self.assertEqual(self.employee.comment, '')
        self.assertFalse(AdminActionLog.objects.filter(action='Исправлены график и бригада').exists())

    def test_selecting_shift_without_equipment_leaves_existing_assignment(self):
        current = self.assign(self.other)
        payload = self.open_card()
        response = self.client.post(self.url, {**payload, 'assignment_equipment': ''})
        self.assertContains(response, 'Выберите технику для указанной смены')
        current.refresh_from_db()
        self.assertIsNone(current.ended_at)

    def test_protected_employee_and_audit_survive_rejected_change(self):
        Employee.objects.filter(pk=self.employee.pk).update(is_protected=True)
        schedule = WorkSchedule.objects.get(code='schedule_12')
        response = self.client.post(self.url, {**self.open_card(), 'work_schedule': schedule.pk,
                                              'brigade_number': '3', 'comment': 'не сохранять'})
        self.assertContains(response, 'изменить её может только её владелец')
        self.employee.refresh_from_db()
        self.assertIsNone(self.employee.work_schedule_id)
        self.assertEqual(self.employee.comment, '')
        self.assertFalse(AdminActionLog.objects.filter(action='Исправлены график и бригада').exists())

    def test_normal_save_preserves_correction_after_its_initial_profile_check(self):
        stale = Employee.objects.get(pk=self.employee.pk)
        schedule = WorkSchedule.objects.get(code='schedule_12')

        def correct_before_update(sender, instance, **kwargs):
            if instance is stale:
                self.employee._save_admin_schedule_correction(schedule, 3)

        pre_save.connect(correct_before_update, sender=Employee)
        try:
            stale.comment = 'Принято'
            stale.save()
        finally:
            pre_save.disconnect(correct_before_update, sender=Employee)
        stale.refresh_from_db()
        self.assertEqual(stale.comment, 'Принято')
        self.assertEqual(stale.work_schedule_id, schedule.pk)
        self.assertEqual(stale.brigade_number, 3)

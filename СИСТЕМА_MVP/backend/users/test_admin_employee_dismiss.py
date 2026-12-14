from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from shifts.models import EmployeeShift, ShiftType

from . import test_employee_card_unified as card_fixture
from .models import AdminActionLog, Employee, EmployeeAccess
from .oup_undo import OUP_ACTION_EMPLOYEE_DISMISSED


class AdminEmployeeDismissTests(TestCase):
    def setUp(self):
        card_fixture.UnifiedEmployeeCardTests.setUp(self)
        card_fixture.UnifiedEmployeeCardTests.login_as(self, self.admin_access)
        self.card = reverse('system_admin_employee_detail', args=[self.employee.pk])
        self.dismiss = reverse('system_admin_employee_dismiss', args=[self.employee.pk])
        self.data = {'dismissed_at': timezone.localdate().isoformat(), 'reason': 'Тест'}

    def test_open_and_cancel_keep_employee_and_access(self):
        self.assertContains(self.client.get(self.card), f'href="{self.dismiss}"', count=1)
        form = self.client.get(self.dismiss)
        self.assertContains(form, 'data-confirm-delay="2"')
        self.assertContains(form, f'href="{self.card}">Отмена')
        self.assertContains(self.client.get(self.card), 'Оформить увольнение')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)
        self.assertTrue(EmployeeAccess.objects.get(employee=self.employee).is_active)
        self.assertFalse(AdminActionLog.objects.filter(action_code=OUP_ACTION_EMPLOYEE_DISMISSED).exists())

    def test_dismiss_once_and_return_to_admin_card(self):
        self.assertRedirects(self.client.post(self.dismiss, self.data), self.card)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.DISMISSED)
        self.assertEqual(self.employee.dismissed_at, timezone.localdate())
        self.assertFalse(self.employee.is_active)
        self.assertFalse(EmployeeAccess.objects.get(employee=self.employee).is_active)
        self.assertNotContains(self.client.get(self.card), self.dismiss)
        self.assertRedirects(self.client.post(self.dismiss, self.data), self.card)
        log = AdminActionLog.objects.get(action_code=OUP_ACTION_EMPLOYEE_DISMISSED)
        self.assertEqual(log.actor, self.admin_employee)
        self.assertEqual(log.comment, 'Тест')
        self.assertTrue(log.undo_payload)

    def test_new_shift_after_opening_form_blocks_post(self):
        self.assertContains(self.client.get(self.dismiss), 'Уволить сотрудника')
        EmployeeShift.objects.create(
            employee=self.employee, opened_by=self.employee, shift_type=ShiftType.DAY, opened_at=timezone.now(),
        )
        response = self.client.post(self.dismiss, self.data)
        self.assertContains(response, 'Увольнение сейчас заблокировано')
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.is_active)
        self.assertTrue(EmployeeAccess.objects.get(employee=self.employee).is_active)

    def test_deactivated_employee_date_prefill_and_validation(self):
        date = timezone.localdate() - timedelta(days=1)
        Employee.objects.filter(pk=self.employee.pk).update(
            status=Employee.Status.DEACTIVATED, is_active=False, dismissed_at=date,
        )
        self.assertContains(self.client.get(self.card), self.dismiss)
        self.assertContains(self.client.get(self.dismiss), f'value="{date.isoformat()}"')
        future = timezone.localdate() + timedelta(days=1)
        response = self.client.post(self.dismiss, {'dismissed_at': future.isoformat()})
        self.assertContains(response, 'Будущее увольнение')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.DEACTIVATED)
        self.assertRedirects(self.client.post(self.dismiss, self.data), self.card)

    def test_self_protected_and_archived_employee_are_excluded_even_on_direct_post(self):
        protected = Employee.objects.create(full_name='Владелец', is_protected=True, status=Employee.Status.ACTIVE)
        Employee.objects.filter(pk=self.employee.pk).update(status=Employee.Status.ARCHIVED, is_active=False)
        for employee in (self.admin_employee, self.employee, protected):
            card = reverse('system_admin_employee_detail', args=[employee.pk])
            dismiss = reverse('system_admin_employee_dismiss', args=[employee.pk])
            self.assertNotContains(self.client.get(card), dismiss)
            self.assertRedirects(self.client.post(dismiss, self.data), card)
            employee.refresh_from_db()
            self.assertNotEqual(employee.status, Employee.Status.DISMISSED)

    def test_oup_specialist_cannot_use_admin_route_even_on_open_shift(self):
        actor = Employee.objects.create(full_name='Специалист ОУП', status=Employee.Status.ACTIVE)
        access = EmployeeAccess.objects.create(
            employee=actor, role=self.oup_role, status=EmployeeAccess.Status.ACTIVATED, access_code='304050',
        )
        card_fixture.UnifiedEmployeeCardTests.login_as(self, access)
        self.client.post(reverse('oup_shift_start'))
        self.assertTrue(EmployeeShift.objects.filter(employee=actor, closed_at=None).exists())
        self.assertRedirects(self.client.post(self.dismiss, self.data), reverse('role_home'), fetch_redirect_response=False)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.is_active)
        form = self.client.get(reverse('oup_employee_dismiss', args=[self.employee.pk]))
        detail = reverse('oup_employee_detail', args=[self.employee.pk])
        self.assertContains(form, f'href="{detail}">Отмена')

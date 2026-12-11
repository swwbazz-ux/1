from django.test import TestCase
from django.urls import reverse

from . import test_employee_card_unified as card_fixture
from .deputy_seats import seat_holder, seat_revision, seat_rows
from .models import AdminActionLog, Employee


class DeputySeatCardTests(TestCase):
    def setUp(self):
        card_fixture.UnifiedEmployeeCardTests.setUp(self)
        card_fixture.UnifiedEmployeeCardTests.login_as(self, self.admin_access)
        self.successor = Employee.objects.create(full_name='Преемник на вахте', status=Employee.Status.ACTIVE)

    def update_seat(self, person, action, revision):
        return self.client.post(reverse('system_admin_employee_deputy_seat', args=(person.pk,)), {
            'seat': 'a', 'action': action, 'revision': revision,
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def test_explicit_transfer_conflict_and_release(self):
        card = self.client.get(reverse('system_admin_employee_detail', args=(self.employee.pk,)))
        self.assertContains(card, 'href="#deputy-seats"')
        initial = card.context['deputy_panel']['revision']
        self.assertEqual(self.update_seat(self.employee, 'assign', initial).status_code, 200)
        stale = self.update_seat(self.successor, 'assign', initial)
        self.assertContains(stale, self.employee.full_name, status_code=409)
        self.assertEqual(seat_holder('a'), self.employee)
        self.assertEqual(self.update_seat(self.successor, 'assign', stale.context['deputy_panel']['revision']).status_code, 200)
        self.assertEqual(seat_holder('a'), self.successor)
        self.assertFalse(self.successor.accesses.exists())
        self.assertTrue(AdminActionLog.objects.filter(actor=self.admin_employee, object_id=str(self.successor.pk),
                                                     comment__contains=self.employee.full_name).exists())
        self.assertEqual(self.update_seat(self.successor, 'release', seat_revision(seat_rows())).status_code, 200)
        self.assertIsNone(seat_holder('a'))

    def test_non_admin_cannot_reassign_or_view_admin_card(self):
        card_fixture.UnifiedEmployeeCardTests.login_as(self, self.employee.accesses.get())
        self.assertEqual(self.update_seat(self.employee, 'assign', seat_revision(seat_rows())).status_code, 403)
        self.assertIsNone(seat_holder('a'))
        card = self.client.get(reverse('system_admin_employee_detail', args=(self.employee.pk,)))
        self.assertRedirects(card, reverse('role_home'), fetch_redirect_response=False)

from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from users.models import Employee, EmployeeAccess, Role

from .models import PilotFeedback


class ManagementFeedbackTests(TestCase):
    def setUp(self):
        role, _ = Role.objects.get_or_create(code='manager', defaults={'name': 'Руководство'})
        employee = Employee.objects.create(full_name='Тестовый руководитель', status=Employee.Status.ACTIVE)
        access = EmployeeAccess.objects.create(employee=employee, role=role, access_code='123456',
                                               status=EmployeeAccess.Status.ACTIVATED)
        session = self.client.session
        session['employee_access_id'] = access.pk
        session.save()
        self.url = reverse('pilot_feedback')
        self.data = {'title': 'Тест повторной отправки', 'priority': 'p2',
                     'category': 'report', 'status': 'new', 'description': 'Проверить выгрузку'}

    def test_locked_database_keeps_draft_for_retry(self):
        with patch.object(PilotFeedback, 'save', side_effect=OperationalError('database is locked')):
            page = self.client.post(self.url, self.data)
        self.assertContains(page, 'База занята')
        self.assertContains(page, 'data-draft-error')
        self.assertContains(page, self.data['description'])
        self.assertFalse(PilotFeedback.objects.exists())
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.assertEqual(PilotFeedback.objects.count(), 1)

    def test_stale_status_change_is_rejected(self):
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        entry = PilotFeedback.objects.get()
        data = {'action': 'change_status', 'feedback_id': entry.pk, 'status': 'in_work',
                'previous_revision': timezone.localtime(entry.updated_at).isoformat()}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        page = self.client.post(self.url, {**data, 'status': 'rejected'}, follow=True)
        self.assertContains(page, 'Замечание уже изменено')
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'in_work')

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import test_employee_card_unified as fixture
from .models import WorkSchedule
from .watch_rules import watch_rule_editor, watch_rules_on


class WatchRuleScreenTests(TestCase):
    def setUp(self):
        fixture.UnifiedEmployeeCardTests.setUp(self)
        fixture.UnifiedEmployeeCardTests.login_as(self, self.admin_access)
        self.url = reverse('system_admin_watch_rules')
        self.day = timezone.localdate() + timedelta(days=1)
        self.additional = WorkSchedule.objects.create(code='qa_17', name='Новый №17', brigade_count=0)

    def test_enter_screen_and_save_only_one_schedule(self):
        references = self.client.get(reverse('system_admin_references'))
        self.assertContains(references, self.url)
        panel = self.client.get(reverse('system_admin_employee_detail', args=(self.employee.pk,)))
        self.assertContains(panel, self.url)
        view = self.client.get(self.url, {'date': self.day})
        rev = view.context['editor']['revision']
        self.assertContains(view, 'График №12/1')
        before = watch_rules_on(self.day)
        data = {'date': self.day.isoformat(), 'schedule': self.additional.code, 'mode': 'b', 'revision': rev}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertEqual(watch_rules_on(self.day), {**before, 'qa_17': {0: 'b'}})
        self.assertEqual(watch_rules_on(self.day - timedelta(days=1)), before)
        conflict = self.client.post(self.url, {**data, 'mode': 'a'})
        self.assertContains(conflict, 'уже изменились', status_code=409)
        self.assertEqual(watch_rules_on(self.day)['qa_17'], {0: 'b'})

    def test_partial_split_post_and_past_edit_do_not_clear_any_cell(self):
        before = watch_rule_editor(self.day)
        data = {'date': self.day, 'revision': before['revision'], 'schedule': 'schedule_12',
                'mode': 'split', 'brigade_1': 'a'}
        self.assertEqual(self.client.post(self.url, data).status_code, 400)
        self.assertEqual(watch_rules_on(self.day), before['rules'])
        self.assertEqual(self.client.post(self.url, {**data, 'date': timezone.localdate()-timedelta(days=1)}).status_code, 400)
        fixture.UnifiedEmployeeCardTests.login_as(self, self.employee.accesses.get())
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, data).status_code, 403)

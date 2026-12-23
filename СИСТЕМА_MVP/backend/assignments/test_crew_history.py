from datetime import timedelta
from io import BytesIO

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import load_workbook

from core.production_time import production_day_bounds, production_work_date
from references.models import Equipment, EquipmentModel, EquipmentType
from users.models import AdminActionLog, DeputySeat, Employee, EmployeeAccess, Role

from .crew_watch_swap import SWAP_ACTION
from .models import CrewPlan, CrewPlanSlot, CrewPlanStatus, WorkShiftType


class CrewHistoryTests(TestCase):
    def setUp(self):
        self.day = production_work_date() - timedelta(days=3)
        self.start, self.end = production_day_bounds(self.day)
        self.url = reverse('deputy_mining_manager_reports')
        self.deputy, self.first, self.second, self.partner = [
            Employee.objects.create(full_name=name, phone=f'+7000000010{i}', status=Employee.Status.ACTIVE)
            for i, name in enumerate(('Руководитель Вахты', 'Первый Иван Иванович', 'Второй Пётр Павлович',
                                      'Стажёров Максим Иванович'))
        ]
        role, _ = Role.objects.get_or_create(code='deputy_mining_manager', defaults={'name': 'Заместитель'})
        self.access = EmployeeAccess.objects.create(employee=self.deputy, role=role, access_code='123456',
                                                    status=EmployeeAccess.Status.ACTIVATED, is_active=True)
        DeputySeat.objects.update_or_create(code='a', defaults={'employee': self.deputy})
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()
        self.truck = self.machine('Самосвал', '22', 'БелАЗ')
        self.exc = self.machine('Экскаватор', '1')

    @staticmethod
    def machine(kind, number, model=''):
        category, _ = EquipmentType.objects.get_or_create(name=kind)
        equipment = Equipment.objects.create(equipment_type=category, garage_number=number)
        if model:
            equipment.model = EquipmentModel.objects.create(name=model, equipment_type=category)
            equipment.save(update_fields=['model'])
        return equipment

    def publish(self, moment, code='driver', *, revision=1, status=CrewPlanStatus.PUBLISHED,
                machine=None, night=False, day=None, **crew):
        role, _ = Role.objects.get_or_create(code=code, defaults={'name': code})
        plan = CrewPlan.objects.create(work_date=day or production_work_date(moment), role=role, status=status,
                                       published_at=moment, revision=revision, published_by=self.deputy)
        if machine:
            CrewPlanSlot.objects.create(plan=plan, equipment=machine,
                                        shift_type=WorkShiftType.SHIFT_2 if night else WorkShiftType.SHIFT_1, **crew)
        return plan

    def event(self, moment, **values):
        entry = AdminActionLog.objects.create(**values)
        AdminActionLog.objects.filter(pk=entry.pk).update(created_at=moment)

    def report(self, **params):
        return self.client.get(self.url, {'date': self.day.isoformat(), **params})

    def test_idle_days_use_last_revision_per_category_with_no_writes_or_current_drafts(self):
        self.publish(self.start - timedelta(days=7), machine=self.truck, reported_employee=self.first,
                     secondary_employee=self.partner)
        self.publish(self.start - timedelta(days=2), 'excavator_operator', machine=self.exc, night=True,
                     employee=self.second, secondary_employee=self.deputy)
        self.publish(self.start, machine=self.truck, status=CrewPlanStatus.DRAFT, employee=self.second)
        self.publish(self.end, machine=self.truck, employee=self.second)
        with CaptureQueriesContext(connection) as queries:
            response = self.report()
            rows = response.context['rows']
            url = response.context['export_url']
            image = self.client.get(url + '&format=image').json()
            workbook = self.client.get(url + '&format=xlsx')
        for query in queries:
            self.assertNotRegex(query['sql'], r'(?i)^\s*(INSERT|UPDATE|DELETE|REPLACE)\b')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertIn('no-store', workbook['Cache-Control'])
        self.assertEqual(len(response.context['editions']), 1)
        self.assertContains(response, f'Без изменений с {self.day - timedelta(days=2):%d.%m.%Y}')
        self.assertEqual([row['type'] for row in rows], ['Экскаватор', 'Самосвал БелАЗ'])
        self.assertEqual(rows[1]['shifts'][0], {'main': 'Первый И.И.', 'partner': 'Стажёр: Стажёров М.И.'})
        self.assertEqual(rows[0]['shifts'][1], {'main': 'Второй П.П.', 'partner': 'Помощник: Руководитель В.'})
        self.assertEqual(image['date'], self.day.strftime('%d.%m.%Y'))
        self.assertEqual(image['rows'][1]['day'], 'Первый И.И.\nСтажёр:\nСтажёров М.И.')
        self.assertIn('Помощник машиниста:', image['rows'][0]['night'])
        sheet = load_workbook(BytesIO(workbook.content)).active
        self.assertEqual(sheet['A1'].value.date(), self.day)
        self.assertEqual(sheet['D3'].value, 'Второй П.П.\nПомощник: Руководитель В.')
        self.assertEqual(sheet['C4'].value, 'Первый И.И.\nСтажёр: Стажёров М.И.')
        self.assertEqual(str(sheet.page_setup.paperSize), str(sheet.PAPERSIZE_A4))
        self.assertEqual(sheet.page_setup.orientation, 'portrait')

    def test_revisions_deduplicate_and_respect_overnight_boundary(self):
        self.publish(self.start - timedelta(minutes=5), machine=self.truck, employee=self.first)
        self.publish(self.start + timedelta(minutes=2), status=CrewPlanStatus.SUPERSEDED,
                     machine=self.truck, reported_employee=self.first)
        self.publish(self.start + timedelta(hours=4), revision=2, status=CrewPlanStatus.SUPERSEDED,
                     machine=self.truck, employee=self.second)
        self.publish(self.end - timedelta(seconds=1), revision=3, machine=self.truck, night=True, employee=self.first)
        self.publish(self.end, machine=self.truck, employee=self.second)
        data = self.report().context
        self.assertEqual([item.key for item in data['editions']], ['', '1100', 'start'])
        self.assertEqual(data['rows'][0]['night'], 'Первый И.И.')
        self.assertEqual(self.report(at='1100').context['rows'][0]['day'], 'Второй П.П.')
        self.assertEqual(self.report(at='start').context['rows'][0]['day'], 'Первый И.И.')
        self.assertEqual(self.report(at='1200').status_code, 409)
        self.assertEqual(self.report(date=self.day + timedelta(days=1)).context['rows'][0]['day'], 'Второй П.П.')

    def test_preceding_watch_does_not_fill_new_watch_and_unpublished_handover_is_empty(self):
        self.publish(self.start - timedelta(days=2), 'excavator_operator', machine=self.exc, employee=self.first)
        self.event(self.start, action='Обмен расстановок вахт', action_code=SWAP_ACTION,
                   object_type='HousingPreparation', old_value='Первая', new_value='Вторая')
        self.assertFalse(self.report().context['rows'])
        self.assertEqual(self.report(date=self.day - timedelta(days=1)).context['selected'].watch, 'Первая')
        self.publish(self.start + timedelta(minutes=3), machine=self.truck, employee=self.second)
        data = self.report().context
        self.assertEqual(data['selected'].watch, 'Вторая')
        self.assertEqual(len(data['editions']), 1)
        self.assertEqual([row['number'] for row in data['rows']], ['22'])

    def test_batch_publication_and_changes_to_hidden_equipment_do_not_duplicate_versions(self):
        self.publish(self.start, machine=self.truck, employee=self.first)
        self.publish(self.start + timedelta(seconds=30), 'excavator_operator', status=CrewPlanStatus.SUPERSEDED,
                     machine=self.exc, employee=self.second)
        plan = self.publish(self.start + timedelta(hours=1), 'excavator_operator', revision=2,
                            machine=self.exc, employee=self.second)
        CrewPlanSlot.objects.create(plan=plan, equipment=self.machine('Экскаватор', '99'),
                                    shift_type=WorkShiftType.SHIFT_1, employee=self.partner)
        data = self.report().context
        self.assertEqual([item.key for item in data['editions']], [''])
        self.assertEqual([row['number'] for row in data['rows']], ['1', '22'])

    def test_late_publication_cannot_change_yesterday_or_leak_into_previous_watch(self):
        self.publish(self.start, machine=self.truck, employee=self.first)
        self.publish(self.end + timedelta(hours=2), 'excavator_operator', day=self.day,
                     machine=self.exc, employee=self.partner)
        self.assertEqual([item['number'] for item in self.report().context['rows']], ['22'])
        tomorrow = self.report(date=self.day + timedelta(days=1))
        self.assertEqual([item['number'] for item in tomorrow.context['rows']], ['1', '22'])

    def test_repair_during_day_and_inactive_people_survive_export_on_previous_edition(self):
        self.publish(self.start, machine=self.truck, employee=self.first)
        self.publish(self.start + timedelta(hours=2), 'excavator_operator', machine=self.exc, employee=self.second)
        self.event(self.start + timedelta(hours=1), action='Техника · ремонт', object_type='Equipment',
                   object_id=str(self.truck.pk), old_value='Активна', new_value='В ремонте')
        Employee.objects.filter(pk=self.first.pk).update(is_active=False)
        Equipment.objects.filter(pk=self.truck.pk).update(is_active=False)
        self.assertTrue(self.report().context['rows'][1]['repair'])
        earlier = self.report(at='0700')
        report = self.client.get(earlier.context['export_url'] + '&format=image').json()
        self.assertFalse(report['rows'][0]['repair'])
        self.assertEqual(report['rows'][0]['day'], 'Первый И.И.')
        self.assertIn('07:00', report['status'])

    def test_empty_published_revision_clears_previous_assignments(self):
        self.publish(self.start - timedelta(days=1), machine=self.truck, employee=self.first)
        self.publish(self.start)
        data = self.report().context
        self.assertEqual(data['rows'], [])
        self.assertEqual(len(data['editions']), 1)
        self.assertEqual(self.report(at='start').status_code, 409)
        self.assertNotContains(self.report(), 'data-max=')

    def test_latest_category_wins_after_reclassification_both_directions(self):
        self.publish(self.start - timedelta(days=1), machine=self.truck, employee=self.first)
        self.publish(self.start, 'crew_tractor', machine=self.truck, employee=self.second)
        self.assertEqual(self.report().context['rows'][0]['type'], 'Тягач')
        self.publish(self.start + timedelta(hours=1), machine=self.truck, employee=self.first)
        rows = self.report().context['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['type'], 'Самосвал БелАЗ')
        self.assertEqual(rows[0]['day'], 'Первый И.И.')

    def test_repair_uses_event_at_cutoff_and_not_todays_equipment_card(self):
        self.publish(self.start - timedelta(days=1), machine=self.truck)
        self.event(self.end, action='Техника · ремонт', object_type='Equipment',
                   object_id=str(self.truck.pk), old_value='В ремонте', new_value='Активна')
        self.assertTrue(self.report().context['rows'][0]['repair'])
        self.assertFalse(self.report(date=self.day + timedelta(days=1)).context['rows'][0]['repair'])

    def test_only_own_fleet_and_no_tests_or_prm(self):
        plan = self.publish(self.start, machine=self.truck, employee=self.first)
        vendor = self.machine('Самосвал', '77')
        Equipment.objects.filter(pk=vendor.pk).update(is_own=False)
        for machine in (vendor, self.machine('Самосвал', 'ТЕСТ-1')):
            CrewPlanSlot.objects.create(plan=plan, equipment=machine, shift_type=WorkShiftType.SHIFT_1)
        self.publish(self.start, 'excavator_operator', machine=self.machine('Экскаватор', 'ЭКС-99'))
        self.publish(self.start, 'crew_prm', machine=self.machine('ПРМ', '007'))
        page = self.report(contractors='1')
        self.assertEqual([r['number'] for r in page.context['rows']], ['22'])
        image = self.client.get(page.context['export_url'] + '&format=image&contractors=1')
        self.assertEqual([r['number'] for r in image.json()['rows']], ['22'])

    def test_stale_exports_are_blocked_and_invalid_dates_cannot_be_substituted(self):
        self.publish(self.start, machine=self.truck, employee=self.first)
        response = self.report()
        url = response.context['export_url']
        self.publish(self.start + timedelta(hours=3), 'excavator_operator', machine=self.exc, employee=self.second)
        for fmt in ('xlsx', 'image'):
            self.assertEqual(self.client.get(url + '&format=' + fmt).status_code, 409)
        self.assertEqual(self.report(date='none').status_code, 400)
        self.assertEqual(self.report(date=production_work_date() + timedelta(days=1)).status_code, 400)
        earlier = self.report(date=self.day - timedelta(days=1))
        self.assertContains(earlier, 'Открыть первую публикацию')
        self.assertNotContains(earlier, 'data-excel')

    def test_unseated_deputy_keeps_old_index_but_cannot_get_history_or_exports(self):
        self.publish(self.start, machine=self.truck, employee=self.first)
        data = self.report().context
        DeputySeat.objects.filter(employee=self.deputy).update(employee=None)
        self.assertContains(self.report(), 'Опубликованные расстановки')
        self.assertNotContains(self.report(), 'data-max=')
        for fmt in ('fragment', 'image', 'xlsx'):
            self.assertEqual(self.client.get(data['export_url'] + '&format=' + fmt).status_code, 403)
        self.client.logout()
        self.assertEqual(self.report().status_code, 302)

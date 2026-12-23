from datetime import date

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from users.models import Employee, EmployeeAccess, Role

from .unloading_wait import UnloadingWait, build_unloading_wait_report


DAY = date(2026, 12, 17)


class UnloadingWaitFormTests(SimpleTestCase):
    def test_one_truck_per_point_and_shift(self):
        report = build_unloading_wait_report(DAY, entries=[
            UnloadingWait(DAY, 'day', 'ККД', '№12', 30),
            UnloadingWait(DAY, 'day', 'ККД', '№5', 10),
            UnloadingWait(DAY, 'day', 'ККД', '№12', 35),
            UnloadingWait(DAY, 'day', 'ККД', '№20', 0),
            UnloadingWait(DAY, 'day', 'СКДР', '№12', 20),
            UnloadingWait(DAY, 'night', 'ККД', '№12', 15),
            UnloadingWait(date(2026, 12, 18), 'day', 'ККД', '№12', 125),
        ])
        day, night = report['shifts']
        kkd, skdr = day['totals']
        self.assertEqual(day['lists'], [[('№5', [10, None]), ('№12', [65, 20])]])
        self.assertEqual((kkd['count'], kkd['minutes'], kkd['hours']), (2, 75, '1,3'))
        self.assertEqual((kkd['avg_minutes'], kkd['avg_hours']), ('37,50', '0,63'))
        self.assertEqual((skdr['count'], skdr['minutes']), (1, 20))
        self.assertEqual(night['lists'], [[('№12', [15, None])]])
        self.assertIsNone(night['totals'][1]['count'])
        sheet = render_to_string('reports/unloading_wait_sheet.html', {'report': report})
        self.assertIn('Ожидание разгрузки СКДР', sheet)
        self.assertIn('37,50', sheet)
        self.assertNotIn('None', sheet)

    def test_full_list_and_rounding_without_fixed_row_ranges(self):
        entries = [UnloadingWait(DAY, 'day', 'ККД', f'№{i}', 72) for i in range(47, 0, -1)]
        entries.append(UnloadingWait(DAY, 'day', 'ККД', 'NHL №57', 72))
        entries.append(UnloadingWait(DAY, 'day', 'ККД', '№1', 6))
        report = build_unloading_wait_report(DAY, 'day', entries)
        shift = report['shifts'][0]
        self.assertEqual([len(group) for group in shift['lists']], [16, 16, 16])
        self.assertEqual(shift['lists'][-1][-1][0], 'NHL №57')
        table = shift['totals'][0]
        self.assertEqual((table['count'], table['minutes'], table['avg_minutes']), (48, 3462, '72,13'))

    def test_missing_and_confirmed_zero_are_distinct(self):
        report = build_unloading_wait_report(DAY, 'night', [
            UnloadingWait(DAY, 'day', 'ККД', '№30', 70),
            UnloadingWait(DAY, 'night', 'СКДР', '№30', 0),
        ])
        missing, zero = report['shifts'][0]['totals']
        self.assertIsNone(missing['minutes'])
        self.assertEqual(zero['minutes'], 0)
        self.assertIsNone(zero['avg_minutes'])
        sheet = render_to_string('reports/unloading_wait_sheet.html', {'report': report})
        self.assertIn('Нет данных по ККД', sheet)
        self.assertIn('<td>0</td>', sheet)
        self.assertNotIn('№30', sheet)


class UnloadingWaitPageTests(TestCase):
    def setUp(self):
        self.url = reverse('dispatcher_unloading_wait')
        self.access = EmployeeAccess.objects.create(
            employee=Employee.objects.create(full_name='Тест отчёта', status=Employee.Status.ACTIVE),
            role=Role.objects.create(code='dispatcher', name='Диспетчер'),
            access_code='571284', status=EmployeeAccess.Status.ACTIVATED,
        )
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()

    def test_period_and_back_link_without_misleading_empty_totals(self):
        for value, expected in [('', ['day', 'night']), ('day', ['day']), ('night', ['night'])]:
            with self.subTest(shift=value):
                page = self.client.get(self.url, {'date': DAY, 'shift_type': value}, HTTP_HOST='localhost')
                self.assertEqual([s['kind'] for s in page.context['report']['shifts']], expected)
                self.assertContains(page, f'{reverse("dispatcher_reports")}?date={DAY}&amp;shift_type={value}')
                self.assertContains(page, 'Данные за выбранный период не загружены')
                release = page.context['static_asset_release']
                self.assertContains(page, f'dispatcher-report-period-v1.js?v={release}-wait-1')
                self.assertContains(page, 'class="wait-totals"', count=len(expected))
                self.assertContains(page, 'class="wait-trucks"', count=len(expected))
                self.assertContains(page, '17.12.2026')
                self.assertNotContains(page, 'data-asu-drop')
                self.assertNotContains(page, 'data-app-realtime-update')
                self.assertNotContains(page, '#DIV/0!')
                self.assertNotContains(page, '<td>0</td>')

    def test_read_only_and_dispatcher_only(self):
        self.assertEqual(self.client.post(self.url, HTTP_HOST='localhost').status_code, 405)
        self.access.role = Role.objects.create(code='manager', name='Руководитель')
        self.access.save(update_fields=['role'])
        self.assertEqual(self.client.get(self.url, HTTP_HOST='localhost').status_code, 403)
        home = self.client.get(reverse('dispatcher_reports'), HTTP_HOST='localhost')
        self.assertNotContains(home, self.url)

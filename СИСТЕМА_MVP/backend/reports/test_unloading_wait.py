from datetime import date, timedelta
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from core.production_time import production_day_bounds
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import Equipment, EquipmentType
from users.models import Employee, EmployeeAccess, Role

from .unloading_wait import UnloadingWait, build_unloading_wait_report


DAY = date(2026, 12, 17)
START, END = production_day_bounds(DAY)


def register_wait(truck, reason, start, end=None):
    return DowntimeEvent.objects.create(
        equipment=truck, reason=DowntimeReason.objects.get(name=reason),
        started_at=start, ended_at=end,
    )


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
        self.assertEqual(night['lists'], [[('№12', [15])]])
        self.assertEqual([row['point'] for row in night['totals']], ['ККД'])
        sheet = render_to_string('reports/unloading_wait_sheet.html', {'report': report})
        self.assertEqual(sheet.count('Ожидание разгрузки СКДР'), 1)
        self.assertEqual(sheet.count('СКДР, мин'), 1)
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
        zero, = report['shifts'][0]['totals']
        self.assertEqual(zero['point'], 'СКДР')
        self.assertEqual(zero['minutes'], 0)
        self.assertIsNone(zero['avg_minutes'])
        sheet = render_to_string('reports/unloading_wait_sheet.html', {'report': report})
        self.assertNotIn('ККД', sheet)
        self.assertIn('Ожидание разгрузки СКДР', sheet)
        self.assertNotIn('wait-trucks', sheet)
        self.assertIn('<td>0</td>', sheet)
        self.assertNotIn('№30', sheet)


class ApplicationWaitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        trucks = EquipmentType.objects.create(name='Самосвал')
        cls.first = Equipment.objects.create(equipment_type=trucks, garage_number='10')
        cls.second = Equipment.objects.create(equipment_type=trucks, garage_number='30')

    def test_split_at_07_and_19_including_previous_shift_and_after_midnight(self):
        kkd = 'Ожидание разгрузки ККД'
        boundary = START + timedelta(hours=12)
        register_wait(self.first, kkd, START - timedelta(minutes=5), START + timedelta(minutes=10))
        register_wait(self.first, kkd, boundary - timedelta(minutes=3), boundary + timedelta(minutes=7))
        register_wait(self.first, kkd, END - timedelta(minutes=25), END + timedelta(minutes=20))
        register_wait(self.second, kkd, START - timedelta(minutes=30), START)
        register_wait(self.second, kkd, END, END + timedelta(minutes=30))
        with self.assertNumQueries(1):
            day, night = build_unloading_wait_report(DAY, now=END)['shifts']
        self.assertEqual(day['lists'], [[('№10', [13])]])
        self.assertEqual(night['lists'], [[('№10', [32])]])
        for shift in (day, night):
            self.assertEqual(build_unloading_wait_report(DAY, shift['kind'], now=END)['shifts'], [shift])

    def test_overlap_open_interval_short_events_and_future_shifts(self):
        skdr = 'Ожидание разгрузки СКДР'
        register_wait(self.first, skdr, START, START + timedelta(minutes=12))
        opened = register_wait(self.first, skdr, START + timedelta(minutes=10))
        for minute in (1, 2, 3):
            first = START + timedelta(minutes=minute)
            register_wait(self.second, skdr, first, first + timedelta(seconds=20))
        now = START + timedelta(minutes=16, seconds=30)
        day, night = build_unloading_wait_report(DAY, now=now)['shifts']
        self.assertEqual(day['lists'], [[('№10', [16.5]), ('№30', [1])]])
        self.assertEqual(day['totals'][0]['point'], 'СКДР')
        self.assertEqual(day['totals'][0]['avg_minutes'], '8,75')
        self.assertEqual(night['totals'], [])
        self.assertEqual(build_unloading_wait_report(DAY, 'day', now=END)['shifts'][0]['totals'][0]['minutes'], 721)
        opened.refresh_from_db()
        self.assertIsNone(opened.ended_at)
        with self.assertNumQueries(0):
            self.assertFalse(build_unloading_wait_report(DAY, 'night', now=now)['has_data'])

    def test_unrelated_waits_and_non_trucks_are_excluded(self):
        excavator = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='5',
        )
        register_wait(excavator, 'Ожидание разгрузки ККД', START, END)
        register_wait(self.first, 'Ожидание разгрузки', START, END)
        register_wait(self.second, 'Ожидание погрузки', START, END)
        self.assertFalse(build_unloading_wait_report(DAY, now=END)['has_data'])

    def test_prepared_entries_do_not_mix_with_app_events(self):
        register_wait(self.first, 'Ожидание разгрузки ККД', START, START + timedelta(minutes=18))
        report = build_unloading_wait_report(DAY, 'day', [UnloadingWait(DAY, 'day', 'ККД', '№10', 40)])
        self.assertFalse(report['from_app'])
        self.assertEqual(report['shifts'][0]['totals'][0]['minutes'], 40)

    def test_ofr_counts_actual_minutes_once_across_shift_boundaries(self):
        reason = 'Ожидание фронта работ'
        boundary = START + timedelta(hours=12)
        register_wait(self.first, reason, START - timedelta(minutes=20), boundary + timedelta(minutes=8))
        register_wait(self.first, reason, boundary - timedelta(minutes=20))
        register_wait(self.second, reason, START, START + timedelta(minutes=30))
        register_wait(self.second, reason, START + timedelta(hours=1), START + timedelta(hours=1, minutes=10))
        register_wait(self.second, 'Ожидание разгрузки ККД', START + timedelta(hours=2), boundary)
        excavator = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='5',
        )
        register_wait(excavator, reason, START, END)
        with self.assertNumQueries(1):
            report = build_unloading_wait_report(DAY, ofr=True, now=boundary + timedelta(minutes=15))
        self.assertTrue(report['from_app'])
        day, night = report['shifts']
        self.assertEqual(day['lists'], [[('№10', [720]), ('№30', [40])]])
        self.assertEqual(day['totals'], [{
            'point': 'ОФР', 'count': 2, 'minutes': 760, 'hours': '12,7',
            'avg_minutes': '380,00', 'avg_hours': '6,33',
        }])
        self.assertEqual(night['lists'], [[('№10', [15])]])
        self.assertEqual(build_unloading_wait_report(DAY, 'day', now=END)['shifts'][0]['lists'], [[('№30', [600])]])

    def test_only_exact_ofr_reasons_count(self):
        for name in ('ОФР', 'Отсутствие  фронта работ', 'ОФР отменено'):
            DowntimeReason.objects.create(name=name)
        for i, name in enumerate(('ОФР', 'Отсутствие  фронта работ', 'ОФР отменено', 'Ожидание погрузки')):
            start = START + timedelta(hours=i)
            register_wait(self.first, name, start, start + timedelta(minutes=10))
        self.assertEqual(build_unloading_wait_report(DAY, 'day', ofr=True, now=END)['shifts'][0]['lists'],
                         [[('№10', [20])]])

    def test_ofr_prepared_data_has_priority_even_if_empty(self):
        register_wait(self.first, 'Ожидание фронта работ', START, END)
        entries = [UnloadingWait(DAY, 'day', 'ОФР', '№30', 15), UnloadingWait(DAY, 'day', 'ККД', '№10', 6)]
        with self.assertNumQueries(0):
            ofr = build_unloading_wait_report(DAY, 'day', entries, ofr=True)
            wait = build_unloading_wait_report(DAY, 'day', entries)
            empty = build_unloading_wait_report(DAY, 'day', [], ofr=True)
        self.assertFalse(ofr['from_app'])
        self.assertEqual(ofr['shifts'][0]['lists'], [[('№30', [15])]])
        self.assertEqual(wait['shifts'][0]['lists'], [[('№10', [6])]])
        self.assertFalse(empty['has_data'])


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

    def test_truck_downtime_title_on_card_and_report(self):
        title = 'Простои самосвалов'
        home = self.client.get(reverse('dispatcher_reports'), {'date': DAY}, HTTP_HOST='localhost')
        self.assertContains(home, f'<h2 id="report-unloading-wait">{title}</h2>', html=True)
        page = self.client.get(self.url, {'date': DAY}, HTTP_HOST='localhost')
        self.assertContains(page, f'<title>{title}</title>', html=True)
        self.assertContains(page, f'<strong>{title}</strong>', html=True)

    def test_period_and_back_link_without_misleading_empty_totals(self):
        for value, expected in [('', ['day', 'night']), ('day', ['day']), ('night', ['night'])]:
            with self.subTest(shift=value):
                page = self.client.get(self.url, {'date': DAY, 'shift_type': value}, HTTP_HOST='localhost')
                self.assertEqual([s['kind'] for s in page.context['report']['shifts']], expected)
                self.assertContains(page, f'{reverse("dispatcher_reports")}?date={DAY}&amp;shift_type={value}')
                self.assertContains(page, 'Из приложения')
                self.assertContains(page, 'За выбранный период нет записей', count=1)
                self.assertNotContains(page, 'Шаблон')
                release = page.context['static_asset_release']
                self.assertContains(page, f'dispatcher-report-period-v1.js?v={release}-ofr-1')
                self.assertNotContains(page, 'class="wait-shift"')
                self.assertNotContains(page, 'class="wait-totals"')
                self.assertNotContains(page, 'class="wait-trucks"')
                self.assertContains(page, f'value="{DAY}"')
                self.assertNotContains(page, 'data-asu-drop')
                self.assertNotContains(page, 'data-app-realtime-update')
                self.assertNotContains(page, '#DIV/0!')
                self.assertNotContains(page, '<td>0</td>')

    @patch('reports.unloading_wait.timezone.now', return_value=END)
    def test_points_follow_each_shift_when_waits_arrive(self, _now):
        truck = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Самосвал'), garage_number='12',
        )
        night = START + timedelta(hours=12)
        register_wait(truck, 'Ожидание разгрузки ККД', night, night + timedelta(minutes=15))
        page = self.client.get(self.url, {'date': DAY}, HTTP_HOST='localhost')
        self.assertNotContains(page, 'data-shift-kind="day"')
        self.assertContains(page, 'data-shift-kind="night"')
        self.assertContains(page, 'Ожидание разгрузки ККД')
        self.assertContains(page, 'ККД, мин')
        self.assertNotContains(page, 'Ожидание разгрузки СКДР')
        self.assertNotContains(page, 'СКДР, мин')
        self.assertNotContains(page, 'Нет данных по')

        register_wait(truck, 'Ожидание разгрузки СКДР', START, START + timedelta(minutes=8))
        page = self.client.get(self.url, {'date': DAY}, HTTP_HOST='localhost')
        day_html, night_html = page.content.decode().split('data-shift-kind="night"')
        self.assertIn('Ожидание разгрузки СКДР', day_html)
        self.assertIn('СКДР, мин', day_html)
        self.assertNotIn('ККД, мин', day_html)
        self.assertIn('<td>8</td>', day_html)
        self.assertIn('ККД, мин', night_html)
        self.assertNotIn('СКДР, мин', night_html)
        self.assertIn('<td>15</td>', night_html)

    def test_page_reads_registered_waits_without_an_upload(self):
        truck = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Самосвал'), garage_number='52',
        )
        for point, minute, duration in (('ККД', 5, 15), ('ККД', 30, 25), ('СКДР', 90, 8)):
            start = START + timedelta(minutes=minute)
            register_wait(truck, f'Ожидание разгрузки {point}', start, start + timedelta(minutes=duration))
        with patch('reports.unloading_wait.timezone.now', return_value=END):
            page = self.client.get(self.url, {'date': DAY, 'shift_type': 'day'}, HTTP_HOST='localhost')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Из приложения')
        self.assertContains(page, 'ККД, мин')
        self.assertContains(page, 'СКДР, мин')
        self.assertContains(page, '№52', count=1)
        self.assertContains(page, '<td>40</td>', count=2)
        self.assertContains(page, '<td>8</td>', count=2)
        self.assertNotContains(page, 'нет записей')

    @patch('reports.unloading_wait.timezone.now', return_value=END)
    def test_ofr_card_period_and_mode_are_separate_from_unloading(self, _now):
        filters = {'date': DAY, 'shift_type': 'night'}
        home = self.client.get(reverse('dispatcher_reports'), filters, HTTP_HOST='localhost')
        link = f'{self.url}?date={DAY}&amp;shift_type=night'
        self.assertContains(home, f'href="{link}"')
        self.assertContains(home, f'href="{link}&amp;mode=ofr"')
        truck = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Самосвал'), garage_number='52',
        )
        register_wait(truck, 'Ожидание разгрузки ККД', END - timedelta(minutes=45), END - timedelta(minutes=25))
        filters['mode'] = 'ofr'
        page = self.client.get(self.url, filters, HTTP_HOST='localhost')
        self.assertContains(page, 'нет записей об ОФР')
        self.assertNotContains(page, 'class="wait-shift"')
        register_wait(truck, 'Ожидание фронта работ', END - timedelta(minutes=25), END)
        page = self.client.get(self.url, filters, HTTP_HOST='localhost')
        self.assertContains(page, 'data-wait-mode="ofr" aria-pressed="true"')
        self.assertContains(page, 'data-shift="night" aria-pressed="true"')
        self.assertContains(page, 'ОФР, мин')
        self.assertContains(page, '<td>25</td>', count=2)
        self.assertNotContains(page, 'ККД, мин')
        self.assertContains(page, f'{reverse("dispatcher_reports")}?date={DAY}&amp;shift_type=night')
        filters['mode'] = 'unloading'
        page = self.client.get(self.url, filters, HTTP_HOST='localhost')
        self.assertContains(page, 'ККД, мин')
        self.assertNotContains(page, 'ОФР, мин')

    def test_read_only_and_dispatcher_only(self):
        self.assertEqual(self.client.post(self.url, HTTP_HOST='localhost').status_code, 405)
        self.access.role = Role.objects.create(code='manager', name='Руководитель')
        self.access.save(update_fields=['role'])
        self.assertEqual(self.client.get(self.url, HTTP_HOST='localhost').status_code, 403)
        home = self.client.get(reverse('dispatcher_reports'), HTTP_HOST='localhost')
        self.assertNotContains(home, self.url)

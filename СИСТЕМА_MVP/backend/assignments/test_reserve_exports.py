import json
from datetime import date, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from openpyxl import load_workbook
from openpyxl.utils import range_boundaries

from core.production_time import production_day_bounds, production_work_date
from references.models import Equipment, EquipmentType
from users.models import DeputySeat, Employee, EmployeeAccess, Role

from .crew_excel_import import read_crew_excel
from .deputy_views import _crew_report_workbook
from .models import CrewOffEquipment, CrewPlan, CrewPlanSlot, CrewPlanStatus, OffEquipmentStatus
from .reserve_exports import reserve_export_response, reserve_groups


RESERVE = [
    {'employee_id': 707, 'full_name': 'Сорокин Артём Ильич', 'profession': 'Слесарь'},
    {'employee_id': 709, 'full_name': 'Арбузов Павел Иванович', 'profession': 'Слесарь'},
    {'employee_id': 703, 'full_name': 'Соколов Николай Петрович', 'profession': 'Водитель самосвала'},
]
GROUPS = [
    {'profession': 'Водитель самосвала', 'names': ['Соколов Н.П.']},
    {'profession': 'Слесарь', 'names': ['Арбузов П.И.', 'Сорокин А.И.']},
]


class ReserveFormatTests(SimpleTestCase):
    day = date(2026, 12, 24)

    def separate(self, fmt, rows=RESERVE):
        return reserve_export_response(
            fmt=fmt, access_id=11, work_date=self.day, watch_name='Вахта №1', rows=rows, version='v1',
        )

    def test_separate_print_and_image_have_only_the_watch_professions_and_short_names(self):
        response = self.separate('xlsx')
        self.assertIn('no-store', response['Cache-Control'])
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(list(sheet.values), [
            ('Резерв на 24.12.2026 · Вахта №1', None), ('Профессия', 'Сотрудник'),
            ('Водитель самосвала', 'Соколов Н.П.'), ('Слесарь', 'Арбузов П.И.'), ('Слесарь', 'Сорокин А.И.'),
        ])
        self.assertEqual(str(sheet.page_setup.paperSize), str(sheet.PAPERSIZE_A4))
        response = self.separate('image')
        self.assertIn('no-store', response['Cache-Control'])
        image = json.loads(response.content)
        self.assertEqual((image['access_id'], image['plan_id'], image['version']), (11, 'reserve', 'v1'))
        self.assertEqual((image['date'], image['status']), ('24.12.2026', 'Вахта №1'))
        self.assertEqual((image['columns'], image['rows'], image['reserve']), ([], [], GROUPS))
        for fmt in ('xlsx', 'image'):
            with self.assertRaises(Http404):
                self.separate(fmt, [])

    def test_grouping_keeps_namesakes_and_excel_escapes_text(self):
        person = dict(RESERVE[0], employee_id=8)
        self.assertEqual(reserve_groups([person, *RESERVE, person])[1]['names'],
                         ['Арбузов П.И.', 'Сорокин А.И.', 'Сорокин А.И.'])
        unsafe = [dict(person, profession='=1+1', full_name='=Волков Иван')]
        sheet = load_workbook(BytesIO(self.separate('xlsx', unsafe).content)).active
        self.assertEqual([cell.value for cell in sheet[3]], ["'=1+1", "'=Волков И."])

    def workbook(self, count, reserve):
        rows = [dict(type='Самосвал', number=str(n), repair=False, day='Иванов П.П.', night='')
                for n in range(1, count + 1)]
        book = _crew_report_workbook(
            rows, self.day, 'Черновик', SimpleNamespace(full_name='Заместитель'), reserve=reserve,
        )
        data = BytesIO()
        book.save(data)
        return load_workbook(BytesIO(data.getvalue())).active, data.getvalue()

    def test_full_duplex_includes_every_employee_outside_fleet_filter_and_import(self):
        names = [f'Работник{n} И.И.' for n in range(40)]
        sheet, data = self.workbook(83, [*GROUPS, {'profession': 'Электрогазосварщик', 'names': names}])
        self.assertEqual(sheet.auto_filter.ref, 'A2:D85')
        self.assertEqual(sheet['A86'].value, 'Резерв')
        self.assertIn('A86:D86', sheet.merged_cells)
        self.assertIn('A87:B87', sheet.merged_cells)
        self.assertIn('C87:D87', sheet.merged_cells)
        self.assertEqual(sheet['C88'].value, 'Арбузов П.И., Сорокин А.И.')
        self.assertEqual(', '.join(sheet[f'C{n}'].value for n in range(89, sheet.max_row + 1)), ', '.join(names))
        areas = [range_boundaries(area.split('!')[1]) for area in sheet.print_area.split(',')]
        split = areas[0][3]
        self.assertEqual(areas, [(1, 3, 4, split), (1, split + 1, 4, sheet.max_row)])
        self.assertGreater(split, 44)
        self.assertEqual(sheet.print_title_rows, '$1:$2')
        self.assertEqual((sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight), (1, 1))
        self.assertEqual(str(sheet.page_setup.paperSize), str(sheet.PAPERSIZE_A4))
        for _, first, _, last in areas:
            height = sum(sheet.row_dimensions[i].height for i in [1, 2, *range(first, last + 1)])
            target = (297 / 25.4 - sheet.page_margins.top - sheet.page_margins.bottom) * 72
            self.assertAlmostEqual(height, target, delta=target * .012)
        imported, skipped = read_crew_excel(data, allow_export=True)
        self.assertEqual(list(imported), ['driver'])
        self.assertEqual(len(imported['driver']), 83)
        self.assertFalse(skipped)

    def test_reserve_only_page_omits_equipment_headings(self):
        sheet, _ = self.workbook(1, GROUPS)
        self.assertEqual(sheet.print_title_rows, '$1:$1')
        self.assertEqual(sheet.print_area, "'Расстановка'!$A$2:$D$3,'Расстановка'!$A$4:$D$6")
        sheet, _ = self.workbook(0, GROUPS)
        self.assertEqual(sheet['A2'].value, 'Резерв')
        self.assertIsNone(sheet.auto_filter.ref)
        self.assertNotIn('День', str(list(sheet.values)))

    def test_long_profession_wraps_once_for_a_group(self):
        profession = 'Водитель автомобиля, занятый на транспортировании горной массы'
        sheet, _ = self.workbook(83, [{'profession': profession, 'names': ['Петров А.А.'] * 24}])
        self.assertEqual(sheet['A87'].value, profession)
        self.assertIsNone(sheet['A88'].value)
        self.assertGreater(sheet.row_dimensions[87].height, sheet.row_dimensions[88].height)
        self.assertEqual(sum((cell.value or '').count('Петров А.А.') for cell in sheet['C']), 24)


class ReserveExportTests(TestCase):
    def setUp(self):
        self.day = production_work_date()
        self.start, _ = production_day_bounds(self.day)
        self.deputy, self.driver, self.partner, self.actual, self.hidden = [
            Employee.objects.create(
                full_name=name, phone=f'+7000000120{i}', status=Employee.Status.ACTIVE, position='Слесарь',
                rotation='График №12/1 Бригада 4' if i == 4 else 'График №12/1 Бригада 1',
            )
            for i, name in enumerate(('Руководитель Вахты', 'Первый Иван', 'Второй Павел', 'Третий Олег', 'Четвёртый Илья'))
        ]
        role, _ = Role.objects.get_or_create(code='deputy_mining_manager', defaults={'name': 'Заместитель'})
        access = EmployeeAccess.objects.create(employee=self.deputy, role=role, access_code='123456',
                                               status=EmployeeAccess.Status.ACTIVATED, is_active=True)
        DeputySeat.objects.update_or_create(code='a', defaults={'employee': self.deputy})
        session = self.client.session
        session['employee_access_id'] = access.pk
        session.save()
        self.role, _ = Role.objects.get_or_create(code='driver', defaults={'name': 'Водитель'})
        self.type, _ = EquipmentType.objects.get_or_create(name='Самосвал')
        self.truck = Equipment.objects.create(equipment_type=self.type, garage_number='22')

    def test_same_watch_pending_draft_and_separate_downloads_read_real_entries(self):
        for person in (self.driver, self.partner, self.hidden):
            CrewOffEquipment.objects.create(employee=person, work_date=self.day, status=OffEquipmentStatus.RESERVE)
        published = CrewPlan.objects.create(work_date=self.day, role=self.role, status=CrewPlanStatus.PUBLISHED,
                                             published_at=self.start)
        CrewPlanSlot.objects.create(plan=published, equipment=self.truck, shift_type='day')
        draft = CrewPlan.objects.create(work_date=self.day, role=self.role, revision=2)
        CrewPlanSlot.objects.create(plan=draft, equipment=self.truck, shift_type='day', secondary_employee=self.partner)
        before = list(CrewOffEquipment.objects.order_by('pk').values())
        published_url = reverse('deputy_mining_manager_export', args=[published.pk])
        draft_url = reverse('deputy_mining_manager_export', args=[draft.pk])
        people = [{'profession': 'Слесарь', 'names': ['Второй П.', 'Первый И.']}]
        self.assertEqual(self.client.get(published_url, {'format': 'image'}).json()['reserve'], people)
        image = self.client.get(draft_url, {'format': 'image'}).json()
        self.assertIn('Второй П.', image['rows'][0]['day'])
        self.assertEqual(image['reserve'], [{'profession': 'Слесарь', 'names': ['Первый И.']}])
        overview = self.client.get(reverse('deputy_off_equipment'), {'status': 'reserve'})
        board = overview.context['reserve_board']
        self.assertEqual(self.client.get(board['max_url']).json()['reserve'], people)
        sheet = load_workbook(BytesIO(self.client.get(board['excel_url']).content)).active
        self.assertEqual(list(sheet.values)[2:], [('Слесарь', 'Второй П.'), ('Слесарь', 'Первый И.')])
        self.assertEqual(list(CrewOffEquipment.objects.order_by('pk').values()), before)
        CrewOffEquipment.objects.filter(employee=self.driver).update(status=OffEquipmentStatus.CLEARED)
        self.assertEqual(self.client.get(board['max_url']).status_code, 409)

    @patch('assignments.reserve.reserve_export_rows', return_value=RESERVE)
    def test_fleet_filters_do_not_change_reserve_or_hide_occupied_draft_seats(self, source):
        plan = CrewPlan.objects.create(work_date=self.day, role=self.role)
        CrewPlanSlot.objects.create(plan=plan, equipment=self.truck, shift_type='day',
                                    employee=self.driver, secondary_employee=self.partner)
        vendor = Equipment.objects.create(equipment_type=self.type, garage_number='77', is_own=False)
        CrewPlanSlot.objects.create(plan=plan, equipment=vendor, shift_type='night', reported_employee=self.actual)
        prm, _ = Role.objects.get_or_create(code='crew_prm', defaults={'name': 'ПРМ'})
        kind, _ = EquipmentType.objects.get_or_create(name='ПРМ')
        CrewPlanSlot.objects.create(plan=CrewPlan.objects.create(work_date=self.day, role=prm),
                                    equipment=Equipment.objects.create(equipment_type=kind, garage_number='035'),
                                    shift_type='day', employee=self.hidden)
        url = reverse('deputy_mining_manager_export', args=[plan.pk])
        before = list(CrewPlanSlot.objects.order_by('pk').values())
        for query, last in (({}, 3), ({'contractors': '1'}, 4)):
            sheet = load_workbook(BytesIO(self.client.get(url, query).content)).active
            self.assertEqual(sheet.auto_filter.ref, f'A2:D{last}')
            self.assertEqual(sheet.cell(last + 1, 1).value, 'Резерв')
            self.assertEqual(sheet.cell(last + 3, 3).value, 'Арбузов П.И., Сорокин А.И.')
        image = self.client.get(url, {'format': 'image', 'contractors': '1'}).json()
        self.assertEqual([row['number'] for row in image['rows']], ['22'])
        self.assertEqual(image['reserve'], GROUPS)
        self.assertEqual(source.call_count, 3)
        for call in source.call_args_list:
            self.assertEqual(call.kwargs['work_date'], self.day)
            self.assertEqual(call.kwargs['exclude_ids'], {
                self.driver.pk, self.partner.pk, self.actual.pk, self.hidden.pk,
            })
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values()), before)

    @patch('assignments.reserve.reserve_export_rows', return_value=RESERVE)
    def test_history_excludes_live_reserve_and_current_snapshot_changes_with_it(self, source):
        yesterday = self.day - timedelta(days=1)
        previous = CrewPlan.objects.create(work_date=yesterday, role=self.role, status=CrewPlanStatus.PUBLISHED,
                                           published_at=self.start - timedelta(hours=1))
        CrewPlanSlot.objects.create(plan=previous, equipment=self.truck, shift_type='day', employee=self.partner)
        today = CrewPlan.objects.create(work_date=self.day, role=self.role, status=CrewPlanStatus.PUBLISHED,
                                        published_at=self.start + timedelta(minutes=5))
        CrewPlanSlot.objects.create(plan=today, equipment=self.truck, shift_type='day', employee=self.driver)
        reports = reverse('deputy_mining_manager_reports')
        with patch('assignments.deputy_views.timezone.now', return_value=self.start + timedelta(hours=1)):
            for params in ({'date': yesterday}, {'at': 'start'}):
                url = self.client.get(reports, params).context['export_url']
                self.assertEqual(self.client.get(url + '&format=image').json()['reserve'], [])
                sheet = load_workbook(BytesIO(self.client.get(url + '&format=xlsx').content)).active
                self.assertEqual(sheet.max_row, 3)
            direct = reverse('deputy_mining_manager_export', args=[previous.pk])
            self.assertEqual(self.client.get(direct, {'format': 'image'}).json()['reserve'], [])
            source.assert_not_called()
            url = self.client.get(reports).context['export_url']
            self.assertEqual(self.client.get(url + '&format=image').json()['reserve'], GROUPS)
            self.assertEqual(source.call_args.kwargs['exclude_ids'], {self.driver.pk})
            source.return_value = []
            self.assertEqual(self.client.get(url + '&format=xlsx').status_code, 409)

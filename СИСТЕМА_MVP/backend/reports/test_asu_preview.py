from datetime import datetime
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from openpyxl import Workbook

from trips.models import Trip
from users.models import Employee, EmployeeAccess, Role

from .asu_preview import MAX_BYTES, preview_asu_workbook


def excel_file(book):
    output = BytesIO()
    book.save(output)
    return SimpleUploadedFile('АСУ ГТК.XLSX', output.getvalue())


class AsuPreviewTests(SimpleTestCase):
    def test_preview_counts_nonempty_rows_and_preserves_original_coordinates(self):
        book = Workbook()
        book.active.title = 'Погрузки'
        book.active['B3'] = 'Экскаватор'
        book.active['D3'] = 'Погрузка'
        book.active['B6'] = 0
        book.active['D6'] = datetime(2026, 12, 14, 0, 0)
        book.active['E7'] = '=1+2'
        book.create_sheet('Простои').append(['ОБЕД', '<текст>'])
        book.create_sheet('Пустой')
        hidden = book.create_sheet('Служебный')
        hidden.append(['Внутренние данные'])
        hidden.sheet_state = 'hidden'

        data = preview_asu_workbook(excel_file(book))
        self.assertEqual([sheet['name'] for sheet in data], ['Погрузки', 'Простои'])
        self.assertEqual(data[0]['columns'], ['B', 'D'])
        self.assertEqual(data[0]['row_count'], 2)
        self.assertEqual(data[0]['rows'][1], {'number': 6, 'values': ['0', '14.12.2026 00:00:00']})
        self.assertEqual(data[1]['rows'][0]['values'], ['ОБЕД', '<текст>'])

    def test_limited_preview_without_losing_counts(self):
        book = Workbook()
        for _ in range(50):
            book.active.append(list(range(32)))
        upload = excel_file(book)
        data = preview_asu_workbook(upload)[0]
        self.assertEqual((data['row_count'], data['column_count']), (50, 32))
        self.assertEqual((len(data['rows']), len(data['columns'])), (12, 24))
        self.assertEqual(len(data['rows'][0]['values']), 24)
        upload.seek(0)
        with patch('reports.asu_preview.MAX_CELLS', 3), self.assertRaises(ValidationError):
            preview_asu_workbook(upload)

    def test_no_empty_invalid_oversized_or_active_workbooks(self):
        oversized = SimpleUploadedFile('big.xlsx', b'1')
        oversized.size = MAX_BYTES + 1
        active = BytesIO(excel_file(Workbook()).read())
        with ZipFile(active, 'a') as archive:
            archive.writestr('xl/vbaProject.bin', b'dummy')
        for upload in (
            SimpleUploadedFile('file.xls', b'text'),
            SimpleUploadedFile('empty.xlsx', b''),
            SimpleUploadedFile('corrupted.xlsx', b'text'),
            SimpleUploadedFile('macro.xlsx', active.getvalue()),
            oversized,
            excel_file(Workbook()),
        ):
            with self.subTest(upload=upload.name), self.assertRaises(ValidationError):
                preview_asu_workbook(upload)


class AsuPreviewAccessTests(TestCase):
    def setUp(self):
        self.access = EmployeeAccess.objects.create(
            employee=Employee.objects.create(full_name='Диспетчер', status=Employee.Status.ACTIVE),
            role=Role.objects.create(code='dispatcher', name='Диспетчер'),
            access_code='571284', status=EmployeeAccess.Status.ACTIVATED,
        )
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()
        self.url = reverse('dispatcher_asu_preview')
        self.book = Workbook()
        self.book.active.append(['К-5', 'ККД', 51])

    def test_dispatcher_grid_and_read_only_preview(self):
        page = self.client.get(reverse('dispatcher_reports'), HTTP_HOST='localhost')
        self.assertContains(page, 'class="gd-report-empty"', count=4)
        self.assertContains(page, 'data-asu-drop', count=1)
        self.assertContains(page, 'class="dispatcher-report-tile ', count=3)
        self.assertContains(page, 'class="gd-report-link"', count=3)
        self.assertNotContains(page, '>Открыть</a>')
        period = f'?date={page.context["filters"]["date_value"]}&amp;shift_type='
        self.assertContains(page, f'href="{reverse("dispatcher_shift_hourly_export")}{period}"')
        self.assertContains(page, 'dispatcher-report-hub-card', count=1)
        self.assertEqual(self.client.get(self.url, HTTP_HOST='localhost').status_code, 405)
        before = Trip.objects.count()
        response = self.client.post(self.url, {'workbook': excel_file(self.book)}, HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response.json()['sheets'][0]['rows'][0]['values'], ['К-5', 'ККД', '51'])
        self.assertEqual(Trip.objects.count(), before)

    def test_no_upload_without_dispatcher_role(self):
        self.access.role = Role.objects.create(code='manager', name='Руководитель')
        self.access.save(update_fields=['role'])
        page = self.client.get(reverse('dispatcher_reports'), HTTP_HOST='localhost')
        self.assertNotContains(page, 'data-asu-drop')
        self.assertNotContains(page, 'dispatcher-report-slots-v1')
        self.assertNotContains(page, 'dispatcher-asu-preview-v1')
        self.assertNotContains(page, 'dispatcher-report-period-v1')
        self.assertNotContains(page, 'class="gd-report-period"')
        self.assertNotContains(page, 'gd-report-link')
        response = self.client.post(self.url, {'workbook': excel_file(self.book)}, HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 403)

    def test_rejects_bad_or_multiple_files(self):
        for files in ([], [excel_file(self.book), excel_file(self.book)], [SimpleUploadedFile('bad.xlsx', b'bad')]):
            response = self.client.post(self.url, {'workbook': files}, HTTP_HOST='localhost')
            self.assertEqual(response.status_code, 400)
            self.assertIn('error', response.json())

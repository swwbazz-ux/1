from datetime import date
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from .models import AdminActionLog, Employee, EmployeeAccess, PersonnelDepartment, PersonnelPosition, Role
from .oup_undo import OUP_ACTION_BULK_EMPLOYEE_CREATED, OUP_ACTION_BULK_EMPLOYEE_UPDATED


HEADERS = (
    'Сотрудник', 'Табельный номер', 'Пол', 'Дата рождения', 'Дата приема',
    'Физическое лицо.Мобильный телефон', 'Должность', 'Приказ о приеме.Подразделение',
    'График работы', 'Состояние', 'Личные данные.Документы', 'Тарифная ставка',
)


class OupExcelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role, _ = Role.objects.update_or_create(code='oup', defaults={'name': 'ОУП', 'is_active': True})
        cls.actor = Employee.objects.create(full_name='Тестовый специалист', status=Employee.Status.ACTIVE)
        cls.access = EmployeeAccess.objects.create(
            employee=cls.actor, role=role, status=EmployeeAccess.Status.ACTIVATED, access_code='836288',
        )
        cls.department = PersonnelDepartment.objects.create(code='qa-import', name='Участок испытаний')
        cls.position = PersonnelPosition.objects.create(code='qa-import', name='Специалист стенда')
        cls.employee = Employee.objects.create(
            status=Employee.Status.ACTIVE, full_name='Иванов Иван Иванович', personnel_number='0412',
            birth_date=date(1991, 3, 5), phone='+79000000011', rotation='Действующий график',
            position=cls.position.name, personnel_position=cls.position,
            department=cls.department.name, personnel_department=cls.department, hr_data='Существующая запись',
        )

    def setUp(self):
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()
        self.url = reverse('oup_employee_excel')

    def upload(self, *rows, start=True):
        if start:
            self.client.post(reverse('oup_shift_start'))
        book = Workbook()
        sheet = book.active
        sheet['A2'] = 'Штатные сотрудники'
        # As in the supplied export, headers start after the report metadata.
        for col, value in enumerate(HEADERS, start=2):
            sheet.cell(row=9, column=col * 2, value=value)
        for line, row in enumerate(rows, start=11):
            sheet.cell(row=line, column=1, value=line - 10)
            for col, value in enumerate(row, start=2):
                sheet.cell(row=line, column=col * 2, value=value)
        buf = BytesIO()
        book.save(buf)
        book.close()
        return self.client.post(
            self.url, {'action': 'upload', 'workbook': SimpleUploadedFile('1c.xlsx', buf.getvalue())},
            follow=True,
        )

    def action(self, response, action, **data):
        return self.client.post(self.url, {
            'action': action, 'draft': response.context['draft']['id'], 'stamp': response.context['stamp'], **data,
        }, follow=True)

    def test_preview_apply_and_repeat_with_stable_identity(self):
        row = (
            self.employee.full_name, '0412', 'Мужской', '05.03.1991', None, '+7 (900) 0000012',
            self.position.name, self.department.name, 'График из файла', 'Болезнь', 'СЕКРЕТ-ТЕСТА', 999999,
        )
        page = self.client.get(reverse('oup_employees'))
        self.assertContains(page, self.url)
        preview = self.upload(row)
        self.assertEqual(preview.context['updated'], 1)
        self.assertContains(preview, '+79000000011')
        self.assertContains(preview, '+79000000012')
        self.assertNotContains(preview, 'СЕКРЕТ-ТЕСТА')
        self.assertNotIn('СЕКРЕТ-ТЕСТА', str(self.client.session.get('oup_excel_draft')))
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000011')

        saved = self.action(preview, 'apply')
        self.assertContains(saved, 'Изменения применены')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000012')
        self.assertEqual(self.employee.rotation, 'Действующий график')
        self.assertEqual(self.employee.hr_data, 'Существующая запись')
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)
        self.assertEqual(self.employee.sex, Employee.Sex.MALE)
        self.assertTrue(AdminActionLog.objects.filter(
            actor=self.actor, action_code=OUP_ACTION_BULK_EMPLOYEE_UPDATED, object_id=str(self.employee.pk),
        ).exists())

        repeated = self.upload(row, start=False)
        self.assertEqual(repeated.context['ready'], 0)
        self.assertEqual(repeated.context['unchanged'], 1)
        self.assertEqual(AdminActionLog.objects.filter(
            object_id=str(self.employee.pk), action_code=OUP_ACTION_BULK_EMPLOYEE_UPDATED,
        ).count(), 1)

    def test_new_employee_has_no_access_and_missing_staff_stay_in_directory(self):
        preview = self.upload((
            'Новый Тестовый Сотрудник', '9911', None, None, '01.12.2026', None,
            self.position.name, self.department.name,
        ))
        self.assertEqual(preview.context['created'], 1)
        self.assertFalse(Employee.objects.filter(personnel_number='9911').exists())
        self.action(preview, 'apply')
        new_staff = Employee.objects.get(personnel_number='9911')
        self.assertEqual(new_staff.hired_at, date(2026, 12, 1))
        self.assertEqual(new_staff.personnel_position, self.position)
        self.assertFalse(EmployeeAccess.objects.filter(employee=new_staff).exists())
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)
        self.assertTrue(AdminActionLog.objects.filter(
            actor=self.actor, action_code=OUP_ACTION_BULK_EMPLOYEE_CREATED, object_id=str(new_staff.pk),
        ).exists())

    def test_homonym_with_wrong_number_can_be_corrected_in_review(self):
        another = Employee.objects.create(
            full_name=self.employee.full_name, personnel_number='8732', birth_date=date(1995, 6, 23),
            status=Employee.Status.ACTIVE, phone='+79000000018',
        )
        preview = self.upload((
            another.full_name, '8112', None, '23.06.1995', '01.12.2026', '+7 (900) 0000019',
            self.position.name, self.department.name,
        ))
        self.assertEqual(preview.context['review'], 1)
        self.assertContains(preview, another.personnel_number)
        self.assertContains(preview, self.employee.personnel_number)
        self.assertNotContains(preview, 'Подтвердить новую карточку')
        checked = self.action(preview, 'number', line=11, personnel_number='8732')
        checked = self.action(checked, 'approve', line=11)
        self.assertEqual(checked.context['ready'], 1)
        self.action(checked, 'apply')
        another.refresh_from_db()
        self.employee.refresh_from_db()
        self.assertEqual(another.phone, '+79000000019')
        self.assertEqual(self.employee.phone, '+79000000011')
        self.assertFalse(Employee.objects.filter(personnel_number='8112').exists())

    def test_duplicate_rows_are_blocked_until_one_is_skipped(self):
        preview = self.upload(
            (self.employee.full_name, '0412', None, None, None, '89000000012'),
            (self.employee.full_name, '0412', None, None, None, '89000000013'),
        )
        self.assertEqual(preview.context['review'], 2)
        self.assertEqual(preview.context['ready'], 0)
        selected = self.action(preview, 'skip', line=12)
        self.assertEqual(selected.context['ready'], 1)
        self.assertEqual(selected.context['skipped'], 1)
        self.action(selected, 'apply')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000012')

    def test_differing_names_and_birthdates_cannot_be_confirmed(self):
        preview = self.upload(('Петров Пётр Петрович', '0412', None, '04.03.1991', None, '89000000012'))
        self.assertEqual(preview.context['review'], 1)
        self.assertContains(preview, 'дата рождения не подтверждает совпадение')
        approved = self.action(preview, 'approve', line=11)
        self.assertEqual(approved.context['ready'], 0)
        self.assertEqual(approved.context['review'], 1)

    def test_checks_staff_state_and_ambiguous_numbers_in_directory(self):
        Employee.objects.create(full_name='Полный тёзка', personnel_number='0412', status=Employee.Status.ACTIVE)
        preview = self.upload(
            (self.employee.full_name, '0412', None, None, None, '89000000012'),
            ('Неактивный статус', '1170', None, None, '01.12.2026', None,
             self.position.name, self.department.name, None, 'Трудовой договор приостановлен'),
        )
        self.assertContains(preview, 'несколько карточек с этим номером')
        self.assertContains(preview, 'Кадровое состояние в файле')
        self.assertEqual(preview.context['review'], 2)

    def test_stale_preview_and_closed_period_refuse_to_write(self):
        row = (self.employee.full_name, '0412', None, None, None, '89000000012')
        preview = self.upload(row, start=False)
        self.assertEqual(preview.context['ready'], 1)
        rejected = self.action(preview, 'apply')
        self.assertNotContains(rejected, 'Изменения применены')
        self.client.post(reverse('oup_shift_start'))
        self.employee.phone = '+79000000013'
        self.employee.save(update_fields=['phone', 'updated_at'])
        rejected = self.action(preview, 'apply')
        self.assertContains(rejected, 'Карточки изменились после предпросмотра')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000013')

    def test_other_role_cannot_open_import(self):
        self.client.session.flush()
        self.assertRedirects(self.client.get(self.url), reverse('role_home'), fetch_redirect_response=False)

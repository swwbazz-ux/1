from datetime import date
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from assignments.off_equipment import off_equipment_workers
from assignments.services import eligible_crew_employee_ids
from settlement.models import HousingPreparation
from settlement.preparation_people import preparation_watch_people
from shifts.models import EmployeeShift, WatchPeriod

from . import oup_views

from .models import (
    AdminActionLog, Employee, EmployeeAccess, PersonnelDepartment, PersonnelPosition, ProductionSpecialization, Role,
    WorkSchedule,
)
from .oup_undo import OUP_ACTION_BULK_EMPLOYEE_CREATED, OUP_ACTION_BULK_EMPLOYEE_UPDATED, OUP_ACTION_EMPLOYEE_DISMISSED
from .work_profiles import approve_temporary_work_transfer, request_temporary_work_transfer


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

    def upload(self, *rows, start=True, declared_count=None):
        if start:
            self.client.post(reverse('oup_shift_start'))
        book = Workbook()
        sheet = book.active
        sheet['A2'] = 'Штатные сотрудники'
        if declared_count is not None:
            sheet['A7'] = 'Всего сотрудников'
            sheet['E7'] = declared_count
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
            'action': action, 'draft': response.context['draft']['id'], 'stamp': response.context['stamp'],
            'dismissal_stamp': response.context['dismissal_stamp'], **data,
        }, follow=True)

    def test_existing_card_and_access_are_preserved_while_new_staff_are_added(self):
        access = EmployeeAccess.objects.create(
            employee=self.employee, role=self.access.role,
            status=EmployeeAccess.Status.ACTIVATED, access_code='836299',
        )
        row = (
            self.employee.full_name, '0412', 'Мужской', '05.03.1991', None, '+7 (900) 0000012',
            self.position.name, self.department.name, 'График из файла', 'Болезнь', 'СЕКРЕТ-ТЕСТА', 999999,
        )
        new_row = (
            'Новый Тестовый Сотрудник', '9911', None, None, '01.12.2026', None,
            self.position.name, self.department.name,
        )
        page = self.client.get(reverse('oup_employees'))
        self.assertContains(page, self.url)
        preview = self.upload(row, new_row)
        self.assertEqual(preview.context['existing'], 1)
        self.assertEqual(preview.context['ready'], 1)
        self.assertNotContains(preview, '+79000000012')
        self.assertNotContains(preview, 'СЕКРЕТ-ТЕСТА')
        self.assertNotIn('СЕКРЕТ-ТЕСТА', str(self.client.session.get('oup_excel_draft')))

        # A manual edit made after the preview survives and does not block the new hire.
        self.employee.phone = '+79000000013'
        self.employee.save(update_fields=['phone', 'updated_at'])
        saved = self.action(preview, 'apply')
        self.assertContains(saved, 'Добавлено сотрудников — 1')
        self.employee.refresh_from_db()
        access.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000013')
        self.assertEqual(self.employee.rotation, 'Действующий график')
        self.assertEqual(self.employee.hr_data, 'Существующая запись')
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)
        self.assertEqual(self.employee.sex, Employee.Sex.UNKNOWN)
        self.assertEqual(access.access_code, '836299')
        self.assertEqual(access.status, EmployeeAccess.Status.ACTIVATED)
        self.assertFalse(AdminActionLog.objects.filter(action_code=OUP_ACTION_BULK_EMPLOYEE_UPDATED).exists())

        repeated = self.upload(row, new_row, start=False)
        self.assertEqual(repeated.context['ready'], 0)
        self.assertEqual(repeated.context['existing'], 2)
        self.assertEqual(Employee.objects.filter(personnel_number='9911').count(), 1)

    def test_cargo_driver_can_be_hired_and_housed_before_equipment_is_decided(self):
        day = timezone.localdate()
        position = PersonnelPosition.objects.get(code='position_003')
        schedule = WorkSchedule.objects.get(code='schedule_12')
        row = (
            'Тестовый Водитель Грузового', '1209', 'Мужской', None, day.strftime('%d.%m.%Y'), None,
            position.name, self.department.name, f'{schedule.name} Бригада №2',
        )
        preview = self.upload(row)
        self.assertEqual(preview.context['ready'], 1)
        self.assertEqual(preview.context['review'], 0)
        self.assertContains(preview, 'Добавить сотрудников (1)')
        self.assertContains(self.action(preview, 'apply'), 'Добавлено сотрудников — 1')
        employee = Employee.objects.get(personnel_number='1209')
        self.assertEqual(employee.personnel_position, position)
        self.assertIsNone(employee.base_specialization_id)
        self.assertEqual((employee.work_schedule_id, employee.brigade_number), (schedule.pk, 2))
        self.assertFalse(employee.accesses.exists())

        board = HousingPreparation(arrival_from=day, incoming_watch_seat='b', beds={})
        self.assertIn(employee.pk, {person['id'] for person in preparation_watch_people(board, queue={})})
        self.assertTrue(off_equipment_workers(day, []).filter(pk=employee.pk).exists())
        self.assertNotIn(employee.pk, eligible_crew_employee_ids('crew_kdm'))

        watch = WatchPeriod.objects.create(name='Тестовая вахта', starts_on=day, ends_on=day, is_active=True)
        assignment = request_temporary_work_transfer(
            employee=employee, target_specialization=ProductionSpecialization.objects.get(code='cargo_kdm_driver'),
            watch_period=watch, requested_by=self.actor,
        )
        approve_temporary_work_transfer(transfer=assignment, reviewed_by=self.actor)
        self.assertIn(employee.pk, eligible_crew_employee_ids('crew_kdm'))

        repeated = self.upload(row, start=False)
        self.assertEqual(repeated.context['existing'], 1)
        self.assertEqual(Employee.objects.filter(personnel_number='1209').count(), 1)

    def test_new_employee_has_no_access_and_missing_staff_stay_in_directory(self):
        preview = self.upload((
            'Новый Тестовый Сотрудник', '9911', None, None, '01.12.2026', None,
            self.position.name, self.department.name,
        ))
        self.assertEqual(preview.context['ready'], 1)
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
        self.assertEqual(checked.context['existing'], 1)
        self.assertEqual(checked.context['ready'], 0)
        another.refresh_from_db()
        self.employee.refresh_from_db()
        self.assertEqual(another.phone, '+79000000018')
        self.assertEqual(self.employee.phone, '+79000000011')
        self.assertFalse(Employee.objects.filter(personnel_number='8112').exists())

    def test_duplicate_new_rows_are_blocked_until_one_is_skipped(self):
        row = ('Новый Тестовый Сотрудник', '9911', None, None, '01.12.2026', None,
               self.position.name, self.department.name)
        preview = self.upload(row, row, declared_count=2)
        self.assertEqual(preview.context['review'], 2)
        self.assertEqual(preview.context['ready'], 0)
        selected = self.action(preview, 'skip', line=12)
        self.assertEqual(selected.context['ready'], 1)
        self.assertEqual(selected.context['skipped'], 1)
        self.assertIn('повторяющиеся табельные номера', selected.context['dismissal_error'])
        self.action(selected, 'apply')
        self.assertEqual(Employee.objects.filter(personnel_number='9911').count(), 1)

    def test_differing_names_and_birthdates_cannot_be_confirmed(self):
        preview = self.upload(('Петров Пётр Петрович', '0412', None, '04.03.1991', None, '89000000012'))
        self.assertEqual(preview.context['review'], 1)
        self.assertContains(preview, 'ФИО в карточке и в файле различаются')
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

    def test_stale_preview_and_closed_period_refuse_to_create(self):
        row = ('Новый Тестовый Сотрудник', '9911', None, None, '01.12.2026', None,
               self.position.name, self.department.name)
        preview = self.upload(row, start=False)
        self.assertEqual(preview.context['ready'], 1)
        rejected = self.action(preview, 'apply')
        self.assertNotContains(rejected, 'Добавлено сотрудников')
        self.client.post(reverse('oup_shift_start'))
        Employee.objects.create(full_name=row[0], personnel_number='9911', status=Employee.Status.ACTIVE)
        rejected = self.action(preview, 'apply')
        self.assertContains(rejected, 'Карточки изменились после проверки')
        self.assertEqual(Employee.objects.filter(personnel_number='9911').count(), 1)

    def test_complete_report_dismisses_confirmed_batch_without_date(self):
        missing = [
            Employee.objects.create(full_name=name, personnel_number=number, status=Employee.Status.ACTIVE)
            for name, number in [('Отсутствующий Первый', '1001'), ('Отсутствующий Второй', '1002')]
        ]
        access = EmployeeAccess.objects.create(
            employee=missing[0], role=self.access.role,
            status=EmployeeAccess.Status.ACTIVATED, access_code='836266',
        )
        occupied = Employee.objects.create(
            full_name='Отсутствующий со сменой', personnel_number='1003', status=Employee.Status.ACTIVE,
        )
        shift = EmployeeShift.objects.create(
            employee=occupied, workplace_code='driver', shift_type='day', opened_at=timezone.now(), opened_by=occupied,
        )
        preview = self.upload((self.employee.full_name, '0412'), declared_count=1)
        self.assertEqual(preview.context['dismissal_ready'], 2)
        self.assertFalse(Employee.objects.filter(pk__in=[e.pk for e in missing], status=Employee.Status.DISMISSED).exists())
        absence_tab = self.client.get(self.url, {'group': 'missing'})
        self.assertContains(absence_tab, 'Перевести в уволенные (2)')
        self.assertContains(absence_tab, 'Открыта рабочая смена')
        self.assertContains(self.action(preview, 'dismiss'), 'Подтвердите, что загрузили актуальный полный список')
        result = self.action(preview, 'dismiss', confirm_full_roster='yes')
        self.assertContains(result, 'Переведено в уволенные — 2')
        for person in missing:
            person.refresh_from_db()
            self.assertEqual(person.status, Employee.Status.DISMISSED)
            self.assertFalse(person.is_active)
            self.assertIsNone(person.dismissed_at)
            self.assertTrue(AdminActionLog.objects.filter(
                actor=self.actor, object_id=str(person.pk), action_code=OUP_ACTION_EMPLOYEE_DISMISSED,
            ).exists())
        access.refresh_from_db()
        self.assertFalse(access.is_active)
        self.assertEqual(access.status, EmployeeAccess.Status.DEACTIVATED)
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        occupied.refresh_from_db()
        self.assertEqual(occupied.status, Employee.Status.ACTIVE)
        self.assertContains(self.client.get(reverse('oup_dismissed_employees')), missing[0].full_name)
        self.assertEqual(result.context['dismissal_ready'], 0)

    def test_individual_decisions_show_basis_and_protect_kept_employee_from_batch(self):
        kept, individual, remaining = [
            Employee.objects.create(full_name=name, personnel_number=number, status=Employee.Status.ACTIVE)
            for name, number in [('Оставляемый Первый', '1001'), ('Проверенный Второй', '1002'), ('Проверенный Третий', '1003')]
        ]
        kept_access, individual_access = [
            EmployeeAccess.objects.create(employee=person, role=self.access.role, status=EmployeeAccess.Status.ACTIVATED)
            for person in (kept, individual)
        ]
        preview = self.upload((self.employee.full_name, '0412'), declared_count=1)
        absence_tab = self.client.get(self.url, {'group': 'missing'})
        self.assertContains(absence_tab, 'Табельного номера 1001 нет в полной выгрузке 1С «1c.xlsx».')
        self.assertContains(absence_tab, 'Оставить в штате')
        self.assertContains(absence_tab, 'Подтвердить увольнение')
        self.assertEqual(absence_tab.context['page'][0]['status'], 'ready')

        result = self.action(preview, 'keep_employee', employee=kept.pk)
        self.assertContains(result, 'Оставлен в штате')
        self.assertEqual(result.context['dismissal_kept'], 1)
        self.assertEqual(result.context['dismissal_ready'], 2)
        stale = self.action(preview, 'dismiss', confirm_full_roster='yes')
        self.assertContains(stale, 'Список отсутствующих изменился')
        malicious = self.action(result, 'dismiss_one', employee=kept.pk)
        self.assertContains(malicious, 'Это решение по сотруднику больше недоступно')

        result = self.action(result, 'dismiss_one', employee=individual.pk)
        self.assertContains(result, f'Переведён в уволенные: {individual.full_name}.')
        individual.refresh_from_db()
        individual_access.refresh_from_db()
        remaining.refresh_from_db()
        self.assertEqual(individual.status, Employee.Status.DISMISSED)
        self.assertIsNone(individual.dismissed_at)
        self.assertFalse(individual_access.is_active)
        self.assertEqual(remaining.status, Employee.Status.ACTIVE)
        self.assertTrue(AdminActionLog.objects.filter(
            actor=self.actor, object_id=str(individual.pk), action_code=OUP_ACTION_EMPLOYEE_DISMISSED,
            comment__contains='Табельного номера 1002 нет в полной выгрузке 1С «1c.xlsx».',
        ).exists())

        applied = self.action(result, 'dismiss', confirm_full_roster='yes')
        self.assertContains(applied, 'Переведено в уволенные — 1')
        remaining.refresh_from_db()
        kept.refresh_from_db()
        kept_access.refresh_from_db()
        self.assertEqual(remaining.status, Employee.Status.DISMISSED)
        self.assertEqual(kept.status, Employee.Status.ACTIVE)
        self.assertTrue(kept_access.is_active)
        self.assertEqual(applied.context['dismissal_kept'], 1)

    def test_kept_employee_can_be_reviewed_again_and_is_specific_to_the_upload(self):
        employee = Employee.objects.create(
            full_name='Сотрудник Для Сверки', personnel_number='1008', status=Employee.Status.ACTIVE,
        )
        rows = ((self.employee.full_name, '0412'),)
        preview = self.upload(*rows, declared_count=1)
        kept = self.action(preview, 'keep_employee', employee=employee.pk)
        reloaded = self.client.get(self.url, {'group': 'missing'})
        self.assertEqual(reloaded.context['dismissal_kept'], 1)
        self.assertContains(reloaded, 'Вернуть на сверку')
        restored = self.action(kept, 'review_employee', employee=employee.pk)
        self.assertEqual(restored.context['dismissal_ready'], 1)
        self.assertEqual(restored.context['dismissal_kept'], 0)
        self.action(restored, 'keep_employee', employee=employee.pk)
        replacement = self.upload(*rows, start=False, declared_count=1)
        self.assertEqual(replacement.context['dismissal_kept'], 0)
        self.assertEqual(replacement.context['dismissal_ready'], 1)

    def test_individual_actions_respect_blockers_and_editing_permissions(self):
        employee = Employee.objects.create(
            full_name='Занятый Сотрудник', personnel_number='1008', status=Employee.Status.ACTIVE,
        )
        EmployeeShift.objects.create(
            employee=employee, workplace_code='driver', shift_type='day', opened_at=timezone.now(), opened_by=employee,
        )
        preview = self.upload((self.employee.full_name, '0412'), declared_count=1)
        self.assertContains(self.action(preview, 'dismiss_one', employee=employee.pk), 'Это решение по сотруднику больше недоступно')
        self.client.post(reverse('oup_shift_close'))
        EmployeeShift.objects.filter(employee=employee).update(closed_at=timezone.now())
        absence_tab = self.client.get(self.url, {'group': 'missing'})
        self.assertNotContains(absence_tab, 'Оставить в штате')
        self.assertNotContains(absence_tab, 'Подтвердить увольнение')
        rejected = self.action(absence_tab, 'dismiss_one', employee=employee.pk)
        self.assertNotContains(rejected, 'Переведён в уволенные')
        employee.refresh_from_db()
        self.assertEqual(employee.status, Employee.Status.ACTIVE)

    def test_unreconciled_report_never_moves_staff_to_dismissed(self):
        preview = self.upload(('Несогласованная Строка', '9111'), declared_count=8)
        self.assertIn('прочитано 1 строк', preview.context['dismissal_error'])
        self.action(preview, 'dismiss', confirm_full_roster='yes')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)

    def test_absence_compares_only_unambiguous_staff_numbers(self):
        recent = Employee.objects.create(
            full_name='Второй Штатный', personnel_number='7001', status=Employee.Status.ACTIVE,
        )
        reappeared = Employee.objects.create(
            full_name='Ранее Уволенный', personnel_number='8467', status=Employee.Status.DISMISSED, is_active=False,
        )
        preview = self.upload(
            (self.employee.full_name, '1412', None, '05.03.1991'), (reappeared.full_name, '8467'),
            declared_count=2,
        )
        self.assertEqual(preview.context['existing'], 1)
        self.assertEqual(preview.context['dismissal_ready'], 1)
        tab = self.client.get(self.url, {'group': 'missing'})
        self.assertContains(tab, 'В файле есть такое ФИО с другим номером')
        self.assertContains(tab, recent.full_name)
        self.action(preview, 'dismiss', confirm_full_roster='yes')
        self.employee.refresh_from_db()
        reappeared.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)
        self.assertEqual(reappeared.status, Employee.Status.DISMISSED)

    def test_changed_dismissal_batch_requires_fresh_review(self):
        preview = self.upload(('Иной Сотрудник', '9111'), declared_count=1)
        self.assertEqual(preview.context['dismissal_ready'], 1)
        Employee.objects.create(full_name='Ещё один сотрудник', personnel_number='2001', status=Employee.Status.ACTIVE)
        self.assertContains(self.action(preview, 'dismiss', confirm_full_roster='yes'), 'Список отсутствующих изменился')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)

    def test_batch_dismissal_rolls_back_if_an_employee_becomes_unavailable(self):
        another = Employee.objects.create(
            full_name='Последний для сверки', personnel_number='4001', status=Employee.Status.ACTIVE,
        )
        preview = self.upload(('Иной Сотрудник', '9111'), declared_count=1)
        self.assertEqual(preview.context['dismissal_ready'], 2)
        real_dismiss = oup_views.dismiss_employee

        def fail_second(**kwargs):
            if kwargs['employee'].pk == another.pk:
                raise ValidationError('Сотрудник недоступен для увольнения.')
            return real_dismiss(**kwargs)

        with patch.object(oup_views, 'dismiss_employee', side_effect=fail_second):
            result = self.action(preview, 'dismiss', confirm_full_roster='yes')
        self.assertContains(result, 'Сотрудник недоступен для увольнения')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.status, Employee.Status.ACTIVE)
        self.assertFalse(AdminActionLog.objects.filter(action_code=OUP_ACTION_EMPLOYEE_DISMISSED).exists())

    def test_other_role_cannot_open_import(self):
        self.client.session.flush()
        self.assertRedirects(self.client.get(self.url), reverse('role_home'), fetch_redirect_response=False)

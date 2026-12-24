import json
import re
from io import BytesIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .app_catalog import employee_login_url
from .forms import (
    AdminEmployeeEditForm,
    AdminEmployeeForm,
    EmployeeCardForm,
    PersonnelPositionReferenceForm,
)
from .role_apps import ROLE_APPS_BY_CODE
from .models import (
    DeputySeat,
    Employee,
    EmployeeAccess,
    PersonnelDepartment,
    PersonnelPosition,
    ProductionSpecialization,
    Role,
    WatchComposition,
    WorkSchedule,
)
from .oup_forms import OupEmployeeForm
from .watch_rules import save_watch_rules, watch_rule_editor


class EmployeeSexModelTests(TestCase):
    def test_default_sex_is_unknown_and_is_not_inferred(self):
        employee = Employee.objects.create(
            full_name='Иванова Анна Сергеевна',
            position='Машинист технологического оборудования',
        )

        self.assertEqual(employee.sex, Employee.Sex.UNKNOWN)
        self.assertEqual(employee.get_sex_display(), 'Не указан')

    def test_all_canonical_sex_values_are_accepted(self):
        for index, sex in enumerate(Employee.Sex.values, start=1):
            with self.subTest(sex=sex):
                employee = Employee(full_name=f'Сотрудник Проверки {index}', sex=sex)
                employee.full_clean()
                employee.save()
                self.assertEqual(employee.sex, sex)

    def test_arbitrary_sex_is_rejected_by_model_and_database(self):
        employee = Employee(full_name='Сотрудник Некорректного Пола', sex='other')
        with self.assertRaises(ValidationError):
            employee.full_clean()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Employee.objects.create(
                    full_name='Сотрудник DB Constraint',
                    sex='other',
                )


class EmployeeSexMigrationTests(TransactionTestCase):
    migrate_from = ('users', '0016_watchcomposition_employee_watch_composition')
    migrate_to = ('users', '0017_employee_sex')

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        old_apps = executor.loader.project_state([self.migrate_from]).apps
        EmployeeBeforeSex = old_apps.get_model('users', 'Employee')
        self.employee_ids = [
            EmployeeBeforeSex.objects.create(
                full_name='Иванова Анна До Миграции',
                position='Лаборант',
            ).pk,
            EmployeeBeforeSex.objects.create(
                full_name='Петров Петр До Миграции',
                position='Водитель',
            ).pk,
        ]

        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])
        self.apps = executor.loader.project_state([self.migrate_to]).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_employees_receive_only_unknown(self):
        EmployeeAfterSex = self.apps.get_model('users', 'Employee')

        self.assertEqual(
            set(
                EmployeeAfterSex.objects
                .filter(pk__in=self.employee_ids)
                .values_list('sex', flat=True)
            ),
            {'unknown'},
        )


class UnifiedEmployeeCardTests(TestCase):
    def test_settlement_category_label_follows_personnel_position(self):
        worker = PersonnelPosition.objects.create(
            code='ui-settlement-worker',
            name='UI категория рабочий',
            settlement_category=PersonnelPosition.SettlementCategory.WORKER,
        )
        itr = PersonnelPosition.objects.create(
            code='ui-settlement-itr',
            name='UI категория ИТР',
            settlement_category=PersonnelPosition.SettlementCategory.ITR,
        )
        unclassified = PersonnelPosition.objects.create(
            code='ui-settlement-empty',
            name='UI категория не указана',
        )
        employee = Employee.objects.create(
            full_name='Проверка Категории',
            phone='+79001112244',
            personnel_position=worker,
            status=Employee.Status.ACTIVE,
        )
        for position, label in (
            (worker, 'Рабочий'),
            (itr, 'ИТР'),
            (unclassified, 'Не указана'),
        ):
            with self.subTest(position=position.code):
                employee.personnel_position = position
                employee.save(update_fields=['personnel_position'])
                form = EmployeeCardForm(instance=employee)

                self.assertEqual(position.settlement_category_label, label)
                self.assertEqual(form.selected_settlement_category_label, label)
                catalog = json.loads(
                    form.fields['base_specialization'].widget.attrs[
                        'data-specialization-catalog'
                    ],
                )
                self.assertEqual(
                    catalog[str(position.id)]['settlement_category_label'],
                    label,
                )

    def setUp(self):
        self.admin_role, _ = Role.objects.update_or_create(code='admin', defaults={'name': 'Администратор'})
        self.oup_role, _ = Role.objects.update_or_create(code='oup', defaults={'name': 'Специалист ОУП'})
        self.driver_role, _ = Role.objects.update_or_create(code='driver', defaults={'name': 'Водитель самосвала'})
        self.truck_specialization = ProductionSpecialization.objects.get(code='haul_truck_driver')
        self.truck_specialization.access_role = self.driver_role
        self.truck_specialization.save(update_fields=['access_role'])
        self.truck_position = PersonnelPosition.objects.get(
            name='Водитель автомобиля, занятый на транспортировании горной массы в технологическом процессе',
        )
        self.department = PersonnelDepartment.objects.get(code='department_001')
        self.schedule = WorkSchedule.objects.get(code='schedule_12')
        self.admin_employee = Employee.objects.create(
            full_name='Администратор Системы',
            phone='+79000000001',
            status=Employee.Status.ACTIVE,
        )
        self.admin_access = EmployeeAccess.objects.create(
            employee=self.admin_employee,
            role=self.admin_role,
            access_code='101010',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        self.employee = Employee.objects.create(
            full_name='Петров Петр',
            phone='+79001112233',
            personnel_position=self.truck_position,
            base_specialization=self.truck_specialization,
            position=self.truck_position.name,
            department=self.department.name,
            personnel_department=self.department,
            work_schedule=self.schedule,
            brigade_number=1,
            rotation=f'{self.schedule.name} Бригада №1',
            status=Employee.Status.ACTIVE,
        )
        EmployeeAccess.objects.create(
            employee=self.employee,
            role=self.driver_role,
            access_code='202020',
            status=EmployeeAccess.Status.ACTIVATED,
        )

    def login_as(self, access):
        session = self.client.session
        session['employee_access_id'] = access.id
        session.save()

    @override_settings(ALLOWED_HOSTS=['admin.driverform.ru', 'oup.driverform.ru'])
    def test_login_links_follow_each_pending_access_on_both_cards(self):
        self.login_as(self.admin_access)
        clerk, _ = Role.objects.get_or_create(code='settlement_clerk', defaults={'name': 'Делопроизводитель'})
        for role, pin in [(clerk, '312345'), (self.oup_role, '412345')]:
            EmployeeAccess.objects.create(employee=self.employee, role=role, access_code=pin,
                                          primary_code_issued_at=timezone.now())
        for view, host in [('system_admin_employee_detail', 'admin.driverform.ru'),
                           ('oup_employee_detail', 'oup.driverform.ru')]:
            with self.subTest(view=view):
                response = self.client.get(reverse(view, args=[self.employee.pk]), HTTP_HOST=host, secure=True)
                self.assertEqual(response.status_code, 200)
                page = response.content.decode()
                self.assertNotIn('/start/', ''.join(re.findall('data-login-url="([^"]+)"', page)))
                self.assertCountEqual(
                    re.findall(r'data-login-url="([^"]+)"[^>]*data-login-code="([^"]+)"', page),
                    [('https://www.driverform.ru/clerk/', '312345'), ('https://oup.driverform.ru/', '412345')],
                )
                for url in ('https://www.driverform.ru/clerk/', 'https://oup.driverform.ru/'):
                    self.assertContains(response, f'data-login-share-text><span>{url}</span>')

    @override_settings(ALLOWED_HOSTS=['admin.driverform.ru', 'admin.localhost'])
    def test_access_links_use_supported_origins(self):
        request = RequestFactory().get('/', HTTP_HOST='admin.driverform.ru', secure=True)
        for code, app in ROLE_APPS_BY_CODE.items():
            with self.subTest(code=code):
                if code in {'settlement_clerk', 'timekeeper', 'site_manager', 'mechanic', 'contractor_dispatcher'}:
                    expected = 'https://www.driverform.ru' + app.start_url
                else:
                    expected = f'https://{app.subdomain}.driverform.ru/'
                self.assertEqual(employee_login_url(request, code), expected)
        self.assertEqual(employee_login_url(request, 'unknown'), 'https://www.driverform.ru/')
        local = RequestFactory().get('/', HTTP_HOST='admin.localhost:8000')
        self.assertEqual(employee_login_url(local, 'settlement_clerk'), 'http://localhost:8000/clerk/')
        self.assertEqual(employee_login_url(local, 'driver'), 'http://driver.localhost:8000/')

    @override_settings(ALLOWED_HOSTS=['admin.driverform.ru', 'oup.driverform.ru'])
    def test_max_install_links_belong_to_individual_pending_admin_accesses(self):
        self.login_as(self.admin_access)
        driver = self.employee.accesses.get(role=self.driver_role)
        driver.status = EmployeeAccess.Status.NOT_ACTIVATED
        driver.primary_code_issued_at = timezone.now()
        driver.save(update_fields=['status', 'primary_code_issued_at'])
        excavator, _ = Role.objects.get_or_create(
            code='excavator_operator', defaults={'name': 'Машинист экскаватора'},
        )
        other = EmployeeAccess.objects.create(employee=self.employee, role=excavator, access_code='721345',
                                              primary_code_issued_at=timezone.now())
        EmployeeAccess.objects.create(employee=self.employee, role=self.oup_role, access_code='311232',
                                      primary_code_issued_at=timezone.now())

        def admin_card():
            return self.client.get(reverse('system_admin_employee_detail', args=[self.employee.pk]),
                                   HTTP_HOST='admin.driverform.ru', secure=True)

        page = admin_card()
        self.assertContains(page, 'aria-label="Скопировать для MAX"', count=2)
        self.assertContains(page, 'data-copy-max', count=2)
        self.assertNotContains(page, '>Скопировать для MAX<')
        self.assertCountEqual(
            re.findall(r'data-login-url="([^"]+)"[^>]*data-login-code="([^"]+)"', page.content.decode()),
            [('https://www.driverform.ru/install/driver/', '202020'),
             ('https://www.driverform.ru/install/excavator/', '721345'),
             ('https://oup.driverform.ru/', '311232')],
        )
        other.status = EmployeeAccess.Status.BLOCKED
        other.save(update_fields=['status'])
        page = admin_card()
        self.assertContains(page, 'Скопировать для MAX', count=1)
        self.assertNotContains(page, '721345')
        self.assertNotContains(page, 'excavator/install/')
        oup = self.client.get(reverse('oup_employee_detail', args=[self.employee.pk]),
                              HTTP_HOST='oup.driverform.ru', secure=True)
        self.assertNotContains(oup, 'Скопировать для MAX')
        self.assertContains(oup, 'data-login-url="https://driver.driverform.ru/"')

    def test_role_change_keeps_edited_access_and_its_own_link(self):
        self.login_as(self.admin_access)
        person = Employee.objects.create(full_name='Тест двух ролей', status=Employee.Status.ACTIVE)
        for code, name, pin in [('settlement_clerk', 'Делопроизводитель', '312345'),
                                ('dispatcher', 'Диспетчер', '412345')]:
            role, _ = Role.objects.get_or_create(code=code, defaults={'name': name})
            edited = EmployeeAccess.objects.create(employee=person, role=role, access_code=pin,
                                                   primary_code_issued_at=timezone.now())
        response = self.client.post(reverse('system_admin_change_access_role', args=[edited.pk]),
                                    {'role': self.oup_role.pk}, follow=True)
        self.assertEqual(response.context['current_role_access'].pk, edited.pk)
        self.assertEqual(response.context['employee_accesses'][0].pk, edited.pk)
        self.assertContains(response, 'data-login-url="https://oup.driverform.ru/"')
        self.assertContains(response, 'data-login-url="https://www.driverform.ru/clerk/"')
        self.assertNotContains(response, 'https://dispatcher.driverform.ru/')
        edited.refresh_from_db()
        self.assertEqual(edited.access_code, '412345')

    def watch_heading(self, employee):
        response = self.client.get(reverse('system_admin_employee_detail', args=(employee.pk,)))
        self.assertContains(response, 'data-card-watch=')
        return response.content.decode().split('data-card-watch=', 1)[1].split('</div>', 1)[0]

    def test_admin_heading_follows_schedule_and_current_deputy(self):
        self.login_as(self.admin_access)
        first = Employee.objects.create(full_name='Соколов Виктор Леонидович', status=Employee.Status.ACTIVE)
        second = Employee.objects.create(full_name='Смирнов Алексей Николаевич', status=Employee.Status.ACTIVE)
        DeputySeat.objects.update_or_create(code='a', defaults={'employee': first})
        DeputySeat.objects.update_or_create(code='b', defaults={'employee': second})
        rewatch = WorkSchedule.objects.create(code='schedule_12_1_2026', name='№ 12/1', brigade_count=4)
        for schedule, watch, leader, other in [
            (self.schedule, 'Вахта №1', first, second), (rewatch, 'Вахта №2', second, first),
        ]:
            with self.subTest(schedule=schedule.code):
                person = Employee.objects.create(full_name=f'Сотрудник {schedule.name}',
                                                 work_schedule=schedule, brigade_number=3)
                heading = self.watch_heading(person)
                self.assertIn(watch, heading)
                self.assertIn(f'<span data-watch-leader>— {leader.full_name.split()[0]}</span>', heading)
                self.assertNotIn(other.full_name.split()[0], heading)
        DeputySeat.objects.filter(code='b').update(employee=None)
        self.assertIn('Руководитель не назначен', self.watch_heading(self.employee))

    def test_admin_heading_when_schedule_unknown(self):
        self.login_as(self.admin_access)
        heading = self.watch_heading(self.admin_employee)
        self.assertIn('Вахта не определена', heading)
        self.assertIn('Проверьте график и бригаду', heading)

    def test_admin_create_and_edit_use_the_same_template(self):
        self.login_as(self.admin_access)
        create_response = self.client.get(reverse('system_admin_employee_create'))
        edit_response = self.client.get(reverse('system_admin_employee_detail', args=[self.employee.id]))

        self.assertTemplateUsed(create_response, 'users/employee_card.html')
        self.assertTemplateUsed(edit_response, 'users/employee_card.html')
        self.assertContains(create_response, 'data-copy-card')
        self.assertContains(create_response, 'data-print-card')
        self.assertContains(create_response, 'form="employee-card-form"', html=False)
        self.assertEqual(create_response.content.decode().count('>Создать сотрудника</button>'), 1)
        self.assertContains(create_response, 'id="employee-status-readonly"', html=False)
        self.assertContains(create_response, 'name="personnel_department"', html=False)
        self.assertContains(create_response, 'name="work_schedule"', html=False)
        self.assertContains(create_response, 'name="brigade_number"', html=False)
        self.assertContains(create_response, 'name="watch_composition"', html=False)
        self.assertContains(create_response, 'name="sex"', html=False)
        self.assertContains(create_response, '<option value="female">Женский</option>', html=False)
        self.assertContains(create_response, 'data-brigade-count="0"', html=False)
        self.assertContains(create_response, 'value="Активен"', html=False)
        self.assertNotContains(create_response, 'id="id_status"', html=False)
        self.assertNotContains(create_response, 'employee-card-submit-row')
        self.assertContains(create_response, '>Выберите доступ</option>', html=False)
        self.assertContains(create_response, '<details class="employee-card-section employee-card-notes"', html=False)
        self.assertContains(edit_response, 'data-copy-target="#id_phone"', html=False)
        for response in (create_response, edit_response):
            self.assertContains(response, 'График и вахта', count=1)
            self.assertContains(response, 'data-admin-assignment-editor', count=1)
            self.assertNotContains(response, 'employee-assignment-equipment-readonly')
            for field in ('hr_data', 'residence_text'):
                self.assertNotIn(field, response.context['form'].fields)
                self.assertNotContains(response, f'name="{field}"')
        self.assertContains(edit_response, 'Фактическое место проживания не назначено.')
        self.assertNotContains(create_response, 'employee-current-residence')
        for field in ('schedule_revision', 'assignment_revision', 'assignment_role', 'assignment_shift_type', 'assignment_equipment'):
            self.assertContains(edit_response, f'name="{field}"', count=1)

    def test_employee_card_shows_settlement_category_of_personnel_position(self):
        self.login_as(self.admin_access)
        self.truck_position.settlement_category = (
            PersonnelPosition.SettlementCategory.WORKER
        )
        self.truck_position.save(update_fields=['settlement_category'])

        response = self.client.get(
            reverse('system_admin_employee_detail', args=[self.employee.id]),
        )

        self.assertContains(response, 'id="employee-settlement-category"', html=False)
        self.assertContains(response, '>Категория для расселения</label>', html=False)
        self.assertContains(
            response,
            '<input id="employee-settlement-category" value="Рабочий" readonly>',
            html=False,
        )

    def test_oup_create_and_edit_use_the_same_template_as_admin(self):
        oup_employee = Employee.objects.create(
            full_name='Иванова Анна',
            phone='+79000000002',
            status=Employee.Status.ACTIVE,
        )
        oup_access = EmployeeAccess.objects.create(
            employee=oup_employee,
            role=self.oup_role,
            access_code='303030',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        self.login_as(oup_access)
        self.client.post(reverse('oup_shift_start'), {'next': reverse('oup_employees')})

        create_response = self.client.get(reverse('oup_employee_create'))
        edit_response = self.client.get(reverse('oup_employee_detail', args=[self.employee.id]))

        self.assertTemplateUsed(create_response, 'users/employee_card.html')
        self.assertTemplateUsed(edit_response, 'users/employee_card.html')
        self.assertContains(create_response, 'employee-card-unified.css')
        self.assertContains(create_response, 'form="employee-card-form"', html=False)
        self.assertEqual(create_response.content.decode().count('>Создать сотрудника</button>'), 1)
        self.assertNotContains(create_response, 'employee-card-submit-row')
        self.assertContains(create_response, 'id="employee-status-readonly"', html=False)
        self.assertContains(create_response, 'value="Активен"', html=False)
        self.assertNotContains(create_response, 'id="id_status"', html=False)
        self.assertContains(create_response, 'data-copy-target="#id_access_role"', html=False)
        self.assertContains(create_response, 'name="sex"', html=False)
        self.assertContains(create_response, '>Выберите доступ</option>', html=False)
        self.assertNotContains(
            create_response,
            'Именно специализация определяет доступность для расстановки и подходящее приложение.',
        )
        self.assertContains(
            create_response,
            '<select id="employee-assignment-shift-readonly" disabled',
            html=False,
        )
        self.assertContains(
            create_response,
            '<select id="employee-assignment-equipment-readonly" disabled',
            html=False,
        )
        self.assertContains(edit_response, 'employee-card-unified.js')

    def test_all_employee_card_forms_save_selected_sex_from_a_select(self):
        form_cases = (
            (EmployeeCardForm, None, '+79000001001'),
            (AdminEmployeeForm, None, '+79000001002'),
            (OupEmployeeForm, None, '+79000001003'),
            (
                AdminEmployeeEditForm,
                Employee.objects.create(
                    full_name='Сотрудник Для Редактирования',
                    phone='+79000001004',
                    sex=Employee.Sex.MALE,
                ),
                '+79000001004',
            ),
        )

        for form_class, instance, phone in form_cases:
            with self.subTest(form=form_class.__name__):
                form = form_class(
                    data={
                        'full_name': f'Проверка Формы {form_class.__name__}',
                        'phone': phone,
                        'sex': Employee.Sex.FEMALE,
                    },
                    instance=instance,
                )
                self.assertEqual(form.fields['sex'].widget.__class__.__name__, 'Select')
                self.assertEqual(
                    [value for value, _label in form.fields['sex'].choices],
                    Employee.Sex.values,
                )
                self.assertTrue(form.is_valid(), form.errors)
                employee = form.save()
                self.assertEqual(employee.sex, Employee.Sex.FEMALE)

    def test_legacy_edit_without_sex_preserves_explicit_value(self):
        employee = Employee.objects.create(
            full_name='Сотрудник с явно заданным полом',
            phone='+79001112234',
            sex=Employee.Sex.MALE,
            status=Employee.Status.ACTIVE,
        )
        form = EmployeeCardForm(
            data={
                'full_name': employee.full_name,
                'phone': employee.phone,
            },
            instance=employee,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().sex, Employee.Sex.MALE)

    def test_employee_export_contains_human_readable_sex(self):
        self.employee.sex = Employee.Sex.FEMALE
        self.employee.save(update_fields=['sex', 'updated_at'])
        self.login_as(self.admin_access)

        response = self.client.get(reverse('system_admin_employee_export'))

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        rows = list(workbook['Сотрудники'].iter_rows(values_only=True))
        self.assertIn('Пол', rows[0])
        exported = next(row for row in rows[1:] if row[0] == self.employee.full_name)
        self.assertEqual(exported[rows[0].index('Пол')], 'Женский')
        self.assertEqual(exported[rows[0].index('Вахта по графику и бригаде')], 'Вахта №2')
        self.assertIsNone(exported[rows[0].index('Утверждённый состав вахты')])

    def test_legacy_rotation_names_the_same_numbered_watch_in_card_and_export(self):
        worker = Employee.objects.create(
            full_name='Сотрудник старого графика', rotation='График №11/1 (ПЕРЕВАХТОВКА) Бригада №2',
        )
        self.login_as(self.admin_access)
        self.assertIn('Вахта №2', self.watch_heading(worker))
        self.assertContains(self.client.get(reverse('system_admin_employee_detail', args=(worker.pk,))),
                            'По данным 1С · Вахта №2')
        export = self.client.get(reverse('system_admin_employee_export'))
        rows = list(load_workbook(BytesIO(export.content), read_only=True).active.values)
        row = next(item for item in rows[1:] if item[0] == worker.full_name)
        self.assertEqual(row[rows[0].index('Вахта по графику и бригаде')], 'Вахта №2')
        worker.refresh_from_db()
        self.assertIsNone(worker.work_schedule_id)

    def test_new_whole_schedule_matches_card_widget_and_legacy_export(self):
        day = timezone.localdate()
        schedule = WorkSchedule.objects.create(code='custom_17', name='График №17', brigade_count=2)
        save_watch_rules(effective_from=day, changes={schedule.code: {0: 'b'}},
                         expected_revision=watch_rule_editor(day)['revision'], actor_access_id=self.admin_access.pk)
        declared = Employee.objects.create(full_name='Сотрудник нового графика', work_schedule=schedule)
        imported = Employee.objects.create(full_name='Сотрудник из старой выгрузки', rotation=schedule.name)
        conflict = Employee.objects.create(full_name='Несовпадение бригад', rotation=f'{schedule.name} Б2',
                                           brigade_number=1)
        self.login_as(self.admin_access)
        form = EmployeeCardForm(instance=declared)
        option = next(option for option in form['work_schedule'].subwidgets
                      if str(option.data['value']) == str(schedule.pk))
        self.assertEqual(option.data['attrs']['data-watch-0'], 'Вахта №2')
        self.assertContains(self.client.get(reverse('system_admin_employee_detail', args=(imported.pk,))),
                            'По данным 1С · Вахта №2')
        export = self.client.get(reverse('system_admin_employee_export'))
        rows = list(load_workbook(BytesIO(export.content), read_only=True).active.values)
        column = rows[0].index('Вахта по графику и бригаде')
        labels = {row[0]: row[column] for row in rows[1:]}
        self.assertEqual(labels[declared.full_name], 'Вахта №2')
        self.assertEqual(labels[imported.full_name], 'Вахта №2')
        self.assertIsNone(labels[conflict.full_name])

    def test_work_schedule_options_distinguish_ordinary_and_rewatch_brigades(self):
        for number, count in [(11, 2), (12, 4)]:
            WorkSchedule.objects.create(code=f'schedule_{number}_1_2026', name=f'№ {number}/1', brigade_count=count)
        form = EmployeeCardForm(instance=self.employee)
        arbuzov, kosarev = 'Вахта №1', 'Вахта №2'
        expected = {
            'schedule_11': [kosarev, arbuzov],
            'schedule_11_1_2026': [arbuzov, kosarev],
            'schedule_12': [kosarev, kosarev, arbuzov, arbuzov],
            'schedule_12_1_2026': [arbuzov, arbuzov, kosarev, kosarev],
        }
        seen = set()
        for option in form['work_schedule'].subwidgets:
            value = option.data['value']
            if not value:
                continue
            code = value.instance.code
            attrs = option.data['attrs']
            labels = {key: label for key, label in attrs.items() if key.startswith('data-watch-')}
            self.assertEqual(labels, {
                f'data-watch-{number}': label for number, label in enumerate(expected.get(code, []), start=1)
            })
            seen.add(code)
        self.assertTrue(expected.keys() <= seen)

    def test_personnel_number_is_visible_in_admin_card_with_copy_action(self):
        self.login_as(self.admin_access)
        response = self.client.get(reverse('system_admin_employee_detail', args=[self.employee.id]))

        self.assertContains(response, 'Табельный номер')
        self.assertContains(response, 'name="personnel_number"', html=False)
        self.assertContains(response, 'data-copy-target="#id_personnel_number"', html=False)
        self.assertNotContains(response, 'type="hidden" name="personnel_number"', html=False)

    def test_phone_validation_is_identical_for_admin_and_oup(self):
        common = {
            'full_name': 'Сидоров Сидор',
            'phone': '+7 800 111-22-33',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
        }
        admin_form = AdminEmployeeForm(data={**common, 'role': self.driver_role.id})
        oup_form = OupEmployeeForm(data=common)

        self.assertFalse(admin_form.is_valid())
        self.assertFalse(oup_form.is_valid())
        self.assertEqual(admin_form.errors['phone'], oup_form.errors['phone'])

    def test_oup_and_admin_cards_accept_a_cargo_driver_without_specialization(self):
        position = PersonnelPosition.objects.get(code='position_003')
        data = {
            'full_name': 'Тестовый Водитель Грузового',
            'phone': '+79009991323',
            'status': Employee.Status.ACTIVE,
            'personnel_position': position.pk,
        }
        for form_class in (OupEmployeeForm, AdminEmployeeForm):
            with self.subTest(form=form_class.__name__):
                form = form_class(data=data)
                self.assertTrue(form.is_valid(), form.errors)
                self.assertIsNone(form.save(commit=False).base_specialization_id)

        employee = Employee.objects.create(
            full_name=data['full_name'],
            phone=data['phone'],
            status=Employee.Status.ACTIVE,
            personnel_position=position,
            position=position.name,
        )
        kdm = ProductionSpecialization.objects.get(code='cargo_kdm_driver')
        finalized = OupEmployeeForm(data={**data, 'base_specialization': kdm.pk}, instance=employee)
        self.assertTrue(finalized.is_valid(), finalized.errors)
        finalized.save()
        later_edit = OupEmployeeForm(data=data, instance=employee)
        self.assertTrue(later_edit.is_valid(), later_edit.errors)
        self.assertEqual(later_edit.save().base_specialization_id, kdm.pk)

    def test_phone_is_normalized_before_save(self):
        form = AdminEmployeeForm(data={
            'full_name': 'Смирнов Семен',
            'phone': '8 (900) 555-44-33',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'role': self.driver_role.id,
        })

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['phone'], '+79005554433')

    def test_personnel_catalogue_is_available_from_admin_references(self):
        self.login_as(self.admin_access)

        registry = self.client.get(reverse('system_admin_references'))
        detail = self.client.get(
            reverse('system_admin_reference_detail', args=['personnel-positions']),
        )

        self.assertContains(registry, 'Кадровые должности')
        self.assertContains(registry, 'Производственные специализации')
        self.assertContains(registry, 'Подразделения')
        self.assertContains(registry, 'Графики работы')
        self.assertContains(detail, 'Официальные должности из 1С')
        self.assertContains(detail, 'Требуется техника')
        self.assertTrue(PersonnelPosition.objects.get(name='Машинист экскаватора').requires_equipment)
        self.assertFalse(PersonnelPosition.objects.get(name='Слесарь-ремонтник').requires_equipment)
        self.assertFalse(PersonnelPosition.objects.get(name='Горный мастер').requires_equipment)
        self.assertContains(detail, 'Разрешенные производственные специализации')

    def test_admin_can_toggle_equipment_requirement_in_position_reference(self):
        self.login_as(self.admin_access)
        position = PersonnelPosition.objects.create(code='qa-position-toggle', name='Рабочая должность')
        url = reverse('system_admin_reference_detail', args=['personnel-positions'])
        fields = {
            'action': 'save', 'record_id': str(position.pk), 'name': position.name,
            'code': position.code, 'settlement_category': 'worker', 'is_active': 'on',
        }
        for enabled in (True, False):
            data = dict(fields)
            if enabled:
                data['requires_equipment'] = 'on'
            response = self.client.post(url, data)
            self.assertEqual(response.status_code, 302)
            position.refresh_from_db()
            self.assertEqual(position.requires_equipment, enabled)

    def test_personnel_position_reference_rejects_default_outside_allowed_list(self):
        excavator_specialization = ProductionSpecialization.objects.get(code='excavator_operator')
        form = PersonnelPositionReferenceForm(data={
            'name': 'Тестовая кадровая должность',
            'code': 'test-personnel-position',
            'requires_specialization': 'on',
            'allowed_specializations': [self.truck_specialization.id],
            'default_specialization': excavator_specialization.id,
            'is_active': 'on',
        })

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors['default_specialization'],
            ['Специализация по умолчанию должна входить в разрешенный список.'],
        )

    def test_shared_employee_card_shells_use_new_cache_versions(self):
        # Версии оболочек поднимаются при каждой заметной правке, и зашитая
        # строка роняла проверку на ровном месте. Сверяем с источником правды:
        # важно, что скрипт отдаёт ту версию, которая объявлена в каталоге.
        expected_versions = {
            'system_admin_service_worker': ROLE_APPS_BY_CODE['admin'].shell_version,
            'oup_service_worker': ROLE_APPS_BY_CODE['oup'].shell_version,
        }

        for view_name, expected_version in expected_versions.items():
            response = self.client.get(reverse(view_name))

            self.assertEqual(response.status_code, 200)
            self.assertContains(response, expected_version)
            self.assertContains(response, 'new Request(url, { cache: "reload" })')
            self.assertContains(response, 'fetch(request, { cache: "no-store" })')
            self.assertNotContains(response, 'ignoreSearch: true')

    def test_shared_desktop_header_uses_standard_geometry(self):
        static_css = Path(__file__).resolve().parents[1] / 'static' / 'css'
        app_stylesheet = (static_css / 'app.css').read_text(encoding='utf-8')
        oup_stylesheet = (static_css / 'oup-workplace-v1.css').read_text(encoding='utf-8')
        oup_period_stylesheet = (static_css / 'oup-work-period-v1.css').read_text(encoding='utf-8')
        oup_responsive_stylesheet = (static_css / 'oup-responsive-layout-v2.css').read_text(
            encoding='utf-8',
        )

        # 128, а не 112: разделов админки стало девять, они укладываются в два
        # ряда, и при прежней высоте второй ряд обрезался. Величину сторожим
        # по-прежнему — от неё считают высоту рабочих панелей на страницах.
        self.assertIn('--admin-console-header-height: 128px;', app_stylesheet)
        self.assertIn('--admin-header-control-height: 40px;', app_stylesheet)
        self.assertIn('--admin-header-icon-size: 40px;', app_stylesheet)
        self.assertIn('--admin-header-identity-column: minmax(210px, 260px);', app_stylesheet)
        self.assertIn('--admin-header-actions-column: minmax(230px, 300px);', app_stylesheet)
        self.assertIn('--admin-header-title-column: clamp(220px, 18vw, 360px);', app_stylesheet)
        self.assertIn('--admin-header-title-column: 280px;', app_stylesheet)
        self.assertIn('--admin-header-title-column: 440px;', app_stylesheet)
        self.assertIn('--admin-header-utility-width: 96px;', app_stylesheet)
        self.assertIn('grid-template-columns: 52px minmax(0, 1fr);', app_stylesheet)
        self.assertIn(
            'grid-template-columns: var(--admin-header-title-column) minmax(0, 1fr);',
            app_stylesheet,
        )
        self.assertIn('font-size: 32px;', app_stylesheet)
        self.assertIn('--oup-header-control-height: 40px;', oup_stylesheet)
        self.assertIn('--oup-header-control-font-size: 13px;', oup_stylesheet)
        self.assertNotIn('clamp(260px, 22vw, 460px)', oup_stylesheet)
        self.assertNotIn('clamp(260px, 22vw, 460px)', oup_responsive_stylesheet)
        self.assertIn(
            'grid-template-columns: var(--oup-header-theme-size) var(--admin-header-utility-width);',
            oup_stylesheet,
        )
        self.assertNotIn('.oup-shift-state', oup_stylesheet)
        self.assertNotIn('.oup-shift-button', oup_stylesheet)
        self.assertIn('grid-template-columns: 12px minmax(0, 1fr) auto;', oup_period_stylesheet)
        self.assertIn('min-height: 58px;', oup_period_stylesheet)
        self.assertNotIn('min-height: 46px;', oup_period_stylesheet)
        self.assertIn(
            'grid-template-columns: 44px var(--admin-header-utility-width);',
            oup_stylesheet,
        )
        self.assertIn('--oup-header-control-height: 44px;', oup_stylesheet)

        include_root = Path(__file__).resolve().parents[1] / 'templates' / 'includes'
        header_template = (include_root / 'oup_header.html').read_text(encoding='utf-8')
        editing_template = (include_root / 'oup_editing_access.html').read_text(encoding='utf-8')
        self.assertNotIn('Рабочий период', header_template)
        self.assertNotIn("url 'oup_shift_start'", header_template)
        self.assertNotIn("url 'oup_shift_close'", header_template)
        self.assertIn('aria-label="Тема и выход"', header_template)
        self.assertIn("url 'oup_shift_start'", editing_template)
        self.assertIn("url 'oup_shift_close'", editing_template)
        self.assertIn('Включить редактирование', editing_template)
        self.assertIn('Завершить редактирование', editing_template)

        # Раньше здесь стояли зашитые версии файлов стилей, и любое их
        # поднятие роняло проверку. Смысл же в другом: три экрана ОУП должны
        # подключать одни и те же файлы одной версии, иначе вид разъедется.
        template_root = Path(__file__).resolve().parents[1] / 'templates' / 'users'
        stylesheets = (
            'oup-workplace-v1.css',
            'oup-work-period-v1.css',
            'oup-responsive-layout-v2.css',
        )
        seen = {name: set() for name in stylesheets}
        for template_name in ('oup_employees.html', 'oup_employee_dismiss.html', 'oup_logs.html'):
            template = (template_root / template_name).read_text(encoding='utf-8')
            for name in stylesheets:
                match = re.search(re.escape(name) + r"' %\}\?v=([\w.-]+)", template)
                self.assertIsNotNone(
                    match, f'{template_name}: не подключён {name} с версией',
                )
                seen[name].add(match.group(1))
        for name, versions in seen.items():
            self.assertEqual(
                len(versions), 1,
                f'{name} подключён с разными версиями: {sorted(versions)}',
            )

    def test_standard_header_theme_buttons_are_icon_only(self):
        self.login_as(self.admin_access)
        response = self.client.get(reverse('system_admin_employee_detail', args=[self.employee.pk]))
        self.assertEqual(response.status_code, 200)
        backend_root = Path(__file__).resolve().parents[1]
        user_templates = backend_root / 'templates' / 'users'
        templates = list(user_templates.glob('system_admin_*.html')) + [
            user_templates / 'employee_card.html',
            backend_root / 'templates' / 'includes' / 'oup_header.html',
        ]

        for template_path in templates:
            template = template_path.read_text(encoding='utf-8')
            if template_path.name == 'employee_card.html':
                template = response.content.decode()
            if re.match(r'{% extends "users/system_admin_[^"]+\.html" %}', template):
                # The auth journal's querystring tag uses the current request.
                template = render_to_string(f'users/{template_path.name}', {'access': self.admin_access},
                                            request=response.wsgi_request)
            matches = re.findall(
                r'(<button\b[^>]*data-admin-theme-toggle[^>]*>)(.*?)</button>',
                template,
                flags=re.DOTALL,
            )
            self.assertTrue(matches, template_path.name)
            for opening_tag, body in matches:
                self.assertIn('data-theme-icon="sun"', opening_tag)
                self.assertIn('aria-label=', opening_tag)
                self.assertEqual(body.strip(), '')

    def test_new_employee_cannot_reuse_an_existing_phone(self):
        form = AdminEmployeeForm(data={
            'full_name': 'Смирнов Семен',
            'phone': '8 (900) 111-22-33',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'role': self.driver_role.id,
        })

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors['phone'],
            ['Этот мобильный номер уже указан в карточке другого сотрудника.'],
        )

    def test_unchanged_legacy_phone_does_not_block_editing(self):
        duplicate = Employee.objects.create(
            full_name='Сотрудник Дубликат',
            phone='89001112233',
            status=Employee.Status.ACTIVE,
        )
        form = OupEmployeeForm(data={
            'full_name': duplicate.full_name,
            'phone': duplicate.phone,
            'status': duplicate.status,
        }, instance=duplicate)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['phone'], '+79001112233')

    def test_create_forms_force_active_employee_status(self):
        common = {
            'full_name': 'Смирнов Семен',
            'phone': '+79005554433',
            'status': Employee.Status.DEACTIVATED,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
        }
        admin_form = AdminEmployeeForm(data={**common, 'role': self.driver_role.id})
        oup_form = OupEmployeeForm(data=common)

        self.assertTrue(admin_form.is_valid(), admin_form.errors)
        self.assertTrue(oup_form.is_valid(), oup_form.errors)
        self.assertEqual(admin_form.cleaned_data['status'], Employee.Status.ACTIVE)
        self.assertEqual(oup_form.cleaned_data['status'], Employee.Status.ACTIVE)

    def test_schedule_and_department_are_shared_structured_fields(self):
        watch_composition = WatchComposition.objects.create(
            code='test-approved-watch-composition',
            name='ТЕСТ_Утверждённый состав вахты',
        )
        common = {
            'full_name': 'Смирнов Семен',
            'phone': '+79005554433',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'personnel_department': self.department.id,
            'work_schedule': self.schedule.id,
            'brigade_number': 4,
            'watch_composition': watch_composition.id,
        }
        admin_form = AdminEmployeeForm(data={**common, 'role': self.driver_role.id})
        oup_form = OupEmployeeForm(data=common)

        self.assertTrue(admin_form.is_valid(), admin_form.errors)
        self.assertTrue(oup_form.is_valid(), oup_form.errors)
        employee = admin_form.save()
        self.assertEqual(employee.personnel_department, self.department)
        self.assertEqual(employee.work_schedule, self.schedule)
        self.assertEqual(employee.brigade_number, 4)
        self.assertEqual(employee.watch_composition, watch_composition)
        self.assertEqual(employee.department, self.department.name)
        self.assertEqual(employee.rotation, f'{self.schedule.name} Бригада №4')

    def test_new_employee_cannot_select_inactive_watch_composition(self):
        inactive_composition = WatchComposition.objects.create(
            code='test-inactive-watch-composition',
            name='ТЕСТ_Неактивный состав вахты',
            is_active=False,
        )
        common = {
            'full_name': 'Смирнов Семен',
            'phone': '+79005554433',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'watch_composition': inactive_composition.id,
        }

        admin_form = AdminEmployeeForm(data={**common, 'role': self.driver_role.id})
        oup_form = OupEmployeeForm(data=common)

        self.assertFalse(admin_form.is_valid())
        self.assertFalse(oup_form.is_valid())
        self.assertIn('watch_composition', admin_form.errors)
        self.assertIn('watch_composition', oup_form.errors)

    def test_existing_inactive_watch_composition_remains_visible(self):
        inactive_composition = WatchComposition.objects.create(
            code='test-current-inactive-watch-composition',
            name='ТЕСТ_Текущий неактивный состав вахты',
            is_active=False,
        )
        employee = Employee.objects.create(
            full_name='Сотрудник с неактивным составом вахты',
            phone='+79001112235',
            status=Employee.Status.ACTIVE,
            watch_composition=inactive_composition,
        )

        admin_form = AdminEmployeeForm(instance=employee)
        oup_form = OupEmployeeForm(instance=employee)

        self.assertTrue(
            admin_form.fields['watch_composition'].queryset.filter(
                pk=inactive_composition.pk,
            ).exists()
        )
        self.assertTrue(
            oup_form.fields['watch_composition'].queryset.filter(
                pk=inactive_composition.pk,
            ).exists()
        )

    def test_brigade_must_belong_to_selected_schedule(self):
        two_brigade_schedule = WorkSchedule.objects.get(code='schedule_11')
        form = AdminEmployeeForm(data={
            'full_name': 'Смирнов Семен',
            'phone': '+79005554433',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'personnel_department': self.department.id,
            'work_schedule': two_brigade_schedule.id,
            'brigade_number': 3,
            'role': self.driver_role.id,
        })

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors['brigade_number'],
            [f'Для графика «{two_brigade_schedule}» доступны бригады с 1 по 2.'],
        )

    def test_schedule_without_brigades_is_valid(self):
        schedule = WorkSchedule.objects.get(code='individual_permanent_site')
        common = {
            'full_name': 'Смирнов Семен',
            'phone': '+79005554433',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'personnel_department': self.department.id,
            'work_schedule': schedule.id,
            'brigade_number': '',
        }
        admin_form = AdminEmployeeForm(data={**common, 'role': self.driver_role.id})
        oup_form = OupEmployeeForm(data=common)

        self.assertTrue(admin_form.is_valid(), admin_form.errors)
        self.assertTrue(oup_form.is_valid(), oup_form.errors)
        employee = admin_form.save()
        self.assertEqual(employee.work_schedule, schedule)
        self.assertIsNone(employee.brigade_number)
        self.assertEqual(employee.rotation, schedule.name)

    def test_schedule_without_brigades_rejects_brigade(self):
        schedule = WorkSchedule.objects.get(code='individual_permanent_site')
        form = AdminEmployeeForm(data={
            'full_name': 'Смирнов Семен',
            'phone': '+79005554433',
            'status': Employee.Status.ACTIVE,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'personnel_department': self.department.id,
            'work_schedule': schedule.id,
            'brigade_number': 1,
            'role': self.driver_role.id,
        })

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors['brigade_number'],
            ['Для выбранного графика бригада не назначается.'],
        )

    def test_oup_registry_filters_by_department_and_schedule_references(self):
        oup_employee = Employee.objects.create(
            full_name='Иванова Анна',
            phone='+79000000002',
            status=Employee.Status.ACTIVE,
        )
        oup_access = EmployeeAccess.objects.create(
            employee=oup_employee,
            role=self.oup_role,
            access_code='303030',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        other_department = PersonnelDepartment.objects.get(code='department_002')
        other_schedule = WorkSchedule.objects.get(code='schedule_11')
        Employee.objects.create(
            full_name='Сотрудник Другого Подразделения',
            phone='+79000000003',
            personnel_department=other_department,
            work_schedule=other_schedule,
            brigade_number=1,
            status=Employee.Status.ACTIVE,
        )
        self.login_as(oup_access)

        response = self.client.get(reverse('oup_employees'), {
            'department': self.department.id,
            'rotation': self.schedule.id,
        })

        self.assertContains(response, self.employee.full_name)
        self.assertNotContains(response, 'Сотрудник Другого Подразделения')
        self.assertContains(response, f'value="{self.department.id}" selected', html=False)
        self.assertContains(response, f'value="{self.schedule.id}" selected', html=False)

    def test_admin_create_forces_active_employee_lifecycle(self):
        self.login_as(self.admin_access)

        response = self.client.post(reverse('system_admin_employee_create'), {
            'full_name': 'Смирнов Семен',
            'phone': '+79005554433',
            'status': Employee.Status.DEACTIVATED,
            'personnel_position': self.truck_position.id,
            'base_specialization': self.truck_specialization.id,
            'role': self.driver_role.id,
        })

        self.assertEqual(response.status_code, 302)
        employee = Employee.objects.get(phone='+79005554433')
        self.assertEqual(employee.status, Employee.Status.ACTIVE)
        self.assertTrue(employee.is_active)

    def test_adding_phone_to_a_card_without_any_access_creates_one(self):
        """Воспроизводит жалобу 2026-08-29: внёс телефон — вход всё равно не узнаёт.

        Карточка и должность у сотрудника были в порядке с самого начала (так
        и завели в 1С, до знакомства с системой), а записи доступа не было —
        например, потому что базовую специализацию проставили в обход формы,
        которая обычно это отслеживает. `sync_employee_production_access`
        запускался только при смене специализации, а её тут никто не менял:
        просто дописали номер в уже существующую карточку. Итог — сколько ни
        сохраняй карточку, доступ не появлялся, и вход был обречён навсегда.
        """
        employee = Employee.objects.create(
            full_name='Мочалов Дмитрий Иванович',
            phone='',
            personnel_position=self.truck_position,
            base_specialization=self.truck_specialization,
            status=Employee.Status.ACTIVE,
        )
        self.assertFalse(EmployeeAccess.objects.filter(employee=employee).exists())
        self.login_as(self.admin_access)

        response = self.client.post(
            reverse('system_admin_employee_detail', args=[employee.id]),
            {
                'full_name': employee.full_name,
                'birth_date': '',
                'sex': employee.sex,
                'personnel_number': employee.personnel_number,
                'phone': '+79617155709',
                'personnel_position': self.truck_position.id,
                'base_specialization': self.truck_specialization.id,
                'position': self.truck_position.name,
                'personnel_department': '',
                'work_category': employee.work_category,
                'status': Employee.Status.ACTIVE,
                'hired_at': employee.hired_at.isoformat() if employee.hired_at else '',
                'residence_text': '',
                'comment': '',
                'hr_data': '',
                'assignment_role': '',
                'assignment_shift_type': '',
                'assignment_equipment': '',
            },
        )

        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        employee.refresh_from_db()
        self.assertEqual(employee.phone, '+79617155709')
        access = EmployeeAccess.objects.filter(employee=employee, role=self.driver_role).first()
        self.assertIsNotNone(access, 'доступ к приложению водителя должен появиться сам')
        self.assertTrue(access.is_active)

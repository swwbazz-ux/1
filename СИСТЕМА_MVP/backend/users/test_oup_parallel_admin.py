from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from shifts.models import EmployeeShift

from .models import AdminActionLog, Employee, EmployeeAccess, PersonnelDepartment, PersonnelPosition, Role


@override_settings(ALLOWED_HOSTS=['testserver', 'oup.localhost'])
class OupParallelAdministratorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        oup, _ = Role.objects.update_or_create(code='oup', defaults={'name': 'ОУП', 'is_active': True})
        admin, _ = Role.objects.update_or_create(code='admin', defaults={'name': 'Администратор', 'is_active': True})
        cls.owner = Employee.objects.create(
            full_name='Стендовая Специалистка ОУП', phone='+79000000501', status=Employee.Status.ACTIVE,
        )
        cls.administrator = Employee.objects.create(
            full_name='Стендовый Администратор', phone='+79000000502', status=Employee.Status.ACTIVE,
            photo='employee_photos/oup-admin-test.png',
        )
        cls.employee = Employee.objects.create(
            full_name='Вымышленный Сотрудник', personnel_number='90503',
            phone='+79000000503', status=Employee.Status.ACTIVE, hired_at=timezone.localdate(),
        )
        cls.owner_access = EmployeeAccess.objects.create(
            employee=cls.owner, role=oup, access_code='582861', status=EmployeeAccess.Status.ACTIVATED,
        )
        cls.admin_access = EmployeeAccess.objects.create(
            employee=cls.administrator, role=admin, access_code='584682', status=EmployeeAccess.Status.ACTIVATED,
        )
        cls.admin_oup_access = EmployeeAccess.objects.create(
            employee=cls.administrator, role=oup, access_code='584682', status=EmployeeAccess.Status.ACTIVATED,
        )

    def sign_in(self, client, access, *, administrator=False):
        endpoint = reverse('oup_admin_login' if administrator else 'login')
        return client.post(endpoint, {
            'phone': access.employee.phone,
            'access_code': access.access_code,
        })

    def setUp(self):
        self.oup = Client(HTTP_HOST='oup.localhost')
        self.admin = Client(HTTP_HOST='oup.localhost')
        self.sign_in(self.oup, self.owner_access)
        self.assertEqual(self.oup.session['employee_access_id'], self.owner_access.pk)
        self.oup.post(reverse('oup_shift_start'))
        self.period = EmployeeShift.objects.get(employee=self.owner, workplace_code='oup', closed_at=None)
        self.detail = reverse('oup_employee_detail', args=[self.employee.pk])
        self.register = reverse('oup_employees')

    def test_explicit_admin_login_while_other_specialist_is_editing(self):
        response = self.admin.get(reverse('login'))
        self.assertContains(response, reverse('oup_admin_login'))

        self.sign_in(self.admin, self.admin_oup_access)
        read_only = self.admin.get(self.register)
        self.assertContains(read_only, 'Только просмотр')
        self.assertContains(read_only, 'Войти как администратор')
        self.assertFalse(read_only.context['can_change_employees'])

        self.assertRedirects(
            self.sign_in(self.admin, self.admin_access, administrator=True),
            self.register, fetch_redirect_response=False,
        )
        self.assertEqual(self.admin.session['employee_access_id'], self.admin_access.pk)
        active = self.admin.get(self.register)
        self.assertTrue(active.context['can_change_employees'])
        self.assertContains(active, 'Редактирование доступно администратору')
        self.assertContains(active, 'employee_photos/oup-admin-test.png')
        self.assertContains(active, self.owner.full_name)
        self.assertRedirects(self.admin.get(reverse('login')), self.register, fetch_redirect_response=False)
        self.assertTrue(self.oup.get(self.register).context['can_change_employees'])

    def test_ordinary_oup_specialist_cannot_use_administrator_login(self):
        refused = self.sign_in(self.admin, self.owner_access, administrator=True)
        self.assertEqual(refused.status_code, 200)
        self.assertIsNone(self.admin.session.get('employee_access_id'))
        self.assertRedirects(self.admin.get(self.register), reverse('role_home'), fetch_redirect_response=False)

    def test_can_switch_from_stale_oup_session_to_administrator_login(self):
        self.sign_in(self.admin, self.admin_oup_access)
        newer_browser = Client(HTTP_HOST='oup.localhost')
        self.sign_in(newer_browser, self.admin_oup_access)
        self.assertEqual(self.admin.post(reverse('oup_shift_start')).status_code, 409)
        self.assertRedirects(
            self.sign_in(self.admin, self.admin_access, administrator=True),
            self.register, fetch_redirect_response=False,
        )
        self.assertEqual(self.admin.session['employee_access_id'], self.admin_access.pk)

    def test_admin_cannot_close_the_specialists_work_period(self):
        self.sign_in(self.admin, self.admin_access, administrator=True)
        self.admin.post(reverse('oup_shift_close'))
        self.admin.post(reverse('oup_shift_start'))
        self.period.refresh_from_db()
        self.assertIsNone(self.period.closed_at)
        self.assertEqual(EmployeeShift.objects.filter(workplace_code='oup', closed_at=None).count(), 1)

    def test_admin_applies_excel_and_specialist_stays_writable(self):
        self.sign_in(self.admin, self.admin_access, administrator=True)
        department = PersonnelDepartment.objects.create(code='qa-import', name='Участок испытаний')
        position = PersonnelPosition.objects.create(code='qa-import', name='Специалист стенда')
        workbook = Workbook()
        workbook.active.append(['Сотрудник', 'Табельный номер', 'Мобильный телефон', 'Должность', 'Подразделение', 'Дата приёма'])
        workbook.active.append([self.employee.full_name, self.employee.personnel_number, '+79000000504'])
        workbook.active.append(['Новый Сотрудник', '90514', None, position.name, department.name, '01.12.2026'])
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()
        url = reverse('oup_employee_excel')
        preview = self.admin.post(url, {
            'action': 'upload', 'workbook': SimpleUploadedFile('staff.xlsx', buffer.getvalue()),
        }, follow=True)
        self.assertContains(preview, 'Добавить сотрудников (1)')
        self.assertEqual(self.employee.phone, '+79000000503')
        result = self.admin.post(url, {
            'action': 'apply', 'draft': preview.context['draft']['id'], 'stamp': preview.context['stamp'],
        }, follow=True)
        self.assertContains(result, 'Добавлено сотрудников — 1')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000503')
        new_employee = Employee.objects.get(personnel_number='90514')
        self.assertTrue(AdminActionLog.objects.filter(actor=self.administrator, object_id=str(new_employee.pk)).exists())
        self.period.refresh_from_db()
        self.assertIsNone(self.period.closed_at)
        self.assertTrue(self.oup.get(self.detail).context['can_submit_employee_card'])

    def test_outdated_card_does_not_overwrite_specialists_changes(self):
        self.sign_in(self.admin, self.admin_access, administrator=True)
        first_version = self.admin.get(self.detail).context['employee_revision']
        data = {
            'employee_revision': first_version,
            'full_name': self.employee.full_name,
            'personnel_number': self.employee.personnel_number,
            'position': 'Специалист стенда',
            'hired_at': self.employee.hired_at.isoformat(),
            'sex': Employee.Sex.UNKNOWN,
            'work_category': Employee.WorkCategory.OTHER,
        }
        owner_saved = self.oup.post(self.detail, {**data, 'phone': '+79000000507'})
        self.assertRedirects(owner_saved, self.detail, fetch_redirect_response=False)
        stale = self.admin.post(self.detail, {**data, 'phone': '+79000000508'})
        self.assertContains(stale, 'Карточка уже изменилась')
        self.assertContains(stale, 'Открыть актуальную карточку')
        self.assertFalse(stale.context['can_submit_employee_card'])
        self.assertEqual(stale.context['employee_revision'], first_version)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000507')
        fresh = self.admin.get(self.detail).context['employee_revision']
        self.assertRedirects(
            self.admin.post(self.detail, {**data, 'phone': '+79000000508', 'employee_revision': fresh}),
            self.detail, fetch_redirect_response=False,
        )
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000508')

    def test_card_opened_before_update_requests_fresh_version(self):
        stale = self.oup.post(self.detail, {
            'full_name': self.employee.full_name,
            'personnel_number': self.employee.personnel_number,
            'hired_at': self.employee.hired_at.isoformat(),
            'phone': '+79000000508',
            'sex': Employee.Sex.UNKNOWN,
            'work_category': Employee.WorkCategory.OTHER,
        })
        self.assertContains(stale, 'Карточка уже изменилась')
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.phone, '+79000000503')

    def test_revoked_admin_session_does_not_inherit_the_specialists_mode(self):
        self.sign_in(self.admin, self.admin_access, administrator=True)
        EmployeeAccess.objects.filter(pk=self.admin_access.pk).update(is_active=False)
        self.assertRedirects(self.admin.get(self.register), reverse('role_home'), fetch_redirect_response=False)
        self.assertTrue(self.oup.get(self.register).context['can_change_employees'])

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .mechanic_invite import INSTALL, OFFICE
from .models import AdminActionLog, Employee, EmployeeAccess, PersonnelDepartment, PersonnelPosition, Role


@override_settings(ALLOWED_HOSTS=['testserver', 'admin.driverform.ru', 'mechanic.driverform.ru'])
class MechanicInviteTests(TestCase):
    def setUp(self):
        admin_role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        self.role, _ = Role.objects.get_or_create(code='mechanic', defaults={'name': 'Механик'})
        admin = Employee.objects.create(full_name='Учебный Администратор', phone='+79000000042', status='active')
        self.actor = EmployeeAccess.objects.create(employee=admin, role=admin_role, access_code='836241',
                                                   status='activated')
        session = self.client.session
        session['employee_access_id'] = self.actor.pk
        session.save()
        self.dept = PersonnelDepartment.objects.create(name='Учебная мастерская', code='training-garage')
        self.job = PersonnelPosition.objects.get_or_create(name='Механик по ремонту учебных машин',
                                                            defaults={'code': 'training-mechanic'})[0]
        self.employee = self.person('01', '8 (900) 000-10-01')
        self.url = reverse('system_admin_employee_detail', args=(self.employee.pk,))
        self.grant = reverse('system_admin_employee_applications', args=(self.employee.pk,))
        self.reset = reverse('system_admin_generate_access', args=(self.employee.pk,))

    def person(self, suffix, phone):
        return Employee.objects.create(
            full_name='Учебный Механик ' + suffix, personnel_number='DEM-' + suffix,
            personnel_position=self.job, personnel_department=self.dept, phone=phone,
            status='active', employment_type=Employee.EmploymentType.STAFF,
        )

    def panel(self):
        return self.client.get(self.url).context['application_panel']

    def save(self, level, **kwargs):
        return self.client.post(self.grant, dict(
            applications=['mechanic'], revision=self.panel()['revision'], mechanic_level=level, **kwargs))

    def issue(self, level):
        response = self.save(level)
        self.assertRedirects(response, self.url + '#mechanic-invite', fetch_redirect_response=False)
        return self.employee.accesses.get(role=self.role)

    def test_field_and_senior_message_are_personal_and_do_not_create_more_logins(self):
        self.assertFalse(self.panel()['mechanic_invite'])
        first = self.issue('field')
        self.assertFalse(first.mechanic_office)
        msg = self.panel()['mechanic_invite']['lines']
        self.assertIn(INSTALL, msg)
        self.assertNotIn(OFFICE, msg)
        self.assertIn('+7 900 000-10-01', ' '.join(msg))
        self.assertIn('придумайте свой ПИН', ' '.join(msg))
        self.assertEqual(self.issue('senior').pk, first.pk)
        msg = self.panel()['mechanic_invite']['lines']
        self.assertIn(OFFICE, msg)
        self.assertIn(INSTALL, msg)
        self.assertEqual(self.employee.accesses.count(), 1)
        self.assertIn('Старший механик', AdminActionLog.objects.filter(
            action_code='employee_applications_updated').latest('pk').new_value)
        page = self.client.get(self.url)
        self.assertContains(page, 'Скопировать для MAX', count=1)
        self.assertIn('no-store', page.headers['Cache-Control'])
        self.assertNotContains(page, '/mechanic/downtimes/')

    def test_pending_login_to_personal_pin_then_level_change_preserves_pin(self):
        item = self.issue('senior')
        user = Client(HTTP_HOST='mechanic.driverform.ru')
        login = user.post('/', {'action': 'continue', 'phone': self.employee.phone}, secure=True)
        self.assertRedirects(login, reverse('activate_access'), fetch_redirect_response=False)
        result = user.post(login.url, {'new_access_code': '493728', 'confirm_access_code': '493728'}, secure=True)
        self.assertEqual(result.status_code, 302)
        item.refresh_from_db()
        self.assertTrue(item.mechanic_office)
        self.assertEqual(item.status, 'activated')
        self.assertEqual(item.access_code, '493728')
        self.assertNotContains(self.client.get(self.url), item.access_code)
        self.assertIn('действующий ПИН', ' '.join(self.panel()['mechanic_invite']['lines']))
        field = self.issue('field')
        self.assertFalse(field.mechanic_office)
        self.assertEqual(field.access_code, item.access_code)
        self.assertNotIn(OFFICE, self.panel()['mechanic_invite']['lines'])

    def test_existing_pin_is_reused_and_never_appears_in_invitation(self):
        other, _ = Role.objects.get_or_create(code='employee_portal', defaults={'name': 'Сотрудник'})
        self.employee.accesses.create(role=other, access_code='471862', status='activated')
        item = self.issue('senior')
        self.assertEqual(item.access_code, '471862')
        self.assertNotContains(self.client.get(self.url), '471862')
        self.assertNotIn('придумайте', ' '.join(self.panel()['mechanic_invite']['lines']))
        self.assertNotIn('471862', str(self.panel()['mechanic_invite']))

    def test_first_pin_button_and_reissue_do_not_share_primary_code(self):
        self.client.post(self.reset, {'role': self.role.pk, 'mechanic_level': 'senior'})
        item = self.employee.accesses.get()
        self.assertTrue(item.mechanic_office)
        self.assertTrue(item.primary_code_issued_at)
        self.assertNotContains(self.client.get(self.url), item.access_code)
        self.client.post(self.reset, {'role': self.role.pk})
        item.refresh_from_db()
        self.assertTrue(item.mechanic_office)
        self.assertNotContains(self.client.get(self.url), item.access_code)

    def test_stale_selection_duplicate_choice_and_unauthorised_requests(self):
        old = self.panel()['revision']
        self.issue('field')
        self.client.post(self.grant, dict(revision=old, applications=['mechanic'], mechanic_level='senior'))
        self.save(['senior', 'field'])
        self.save('admin')
        guest = Client()
        guest.post(self.grant, dict(revision=self.panel()['revision'], applications=['mechanic'],
                                    mechanic_level='senior'))
        self.assertFalse(self.employee.accesses.get().mechanic_office)
        rev = self.panel()['revision']
        self.employee.phone = '+79000001022'
        self.employee.save()
        self.client.post(self.grant, dict(revision=rev, applications=['mechanic'], mechanic_level='senior'))
        self.assertFalse(self.employee.accesses.get().mechanic_office)

    def test_no_invitation_on_ambiguous_or_ineligible_profile(self):
        self.person('02', '+79000001001')
        self.save('senior')
        self.assertFalse(self.employee.accesses.exists())
        self.employee.phone = '+79000001100'
        self.employee.personnel_position = None
        self.employee.save()
        self.save('senior')
        self.assertFalse(self.employee.accesses.exists())
        self.employee.accesses.create(role=self.role, status='activated', access_code='468290')
        self.assertIn('должность', self.panel()['mechanic_invite']['problem'])
        self.assertNotContains(self.client.get(self.url), 'Скопировать для MAX')

    def test_downgrade_removal_and_block(self):
        item = self.issue('senior')
        self.client.post(self.grant, {'revision': self.panel()['revision'], 'applications': []})
        item.refresh_from_db()
        self.assertFalse(item.mechanic_office)
        self.assertFalse(self.panel()['mechanic_invite'])
        item = self.issue('senior')
        item.blocked_at = timezone.now()
        item.status = 'blocked'
        item.is_active = False
        item.save(update_fields=['blocked_at', 'status', 'is_active'])
        item.refresh_from_db()
        self.assertFalse(item.mechanic_office)
        self.assertIsNone(self.panel()['mechanic_invite'])
        self.assertNotContains(self.client.get(self.url), 'Скопировать для MAX')

    def test_changing_role_never_carries_over_office_access(self):
        item = self.issue('senior')
        item.role, _ = Role.objects.get_or_create(code='dispatcher', defaults={'name': 'Диспетчер'})
        item.save(update_fields=['role'])
        item.refresh_from_db()
        self.assertFalse(item.mechanic_office)
        self.assertNotContains(self.client.get(self.url), 'Скопировать для MAX')

    def test_existing_role_change_and_revocation_after_restoration(self):
        dispatcher, _ = Role.objects.get_or_create(code='dispatcher', defaults={'name': 'Диспетчер'})
        item = self.employee.accesses.create(role=dispatcher, status='activated', access_code='479135')
        route = reverse('system_admin_change_access_role', args=[item.pk])
        response = self.client.post(route, {'role': self.role.pk, 'mechanic_level': 'senior'})
        self.assertRedirects(response, self.url + '#mechanic-invite', fetch_redirect_response=False)
        item.refresh_from_db()
        self.assertTrue(item.mechanic_office)
        self.assertEqual(item.access_code, '479135')
        self.assertNotContains(self.client.get(self.url), item.access_code)
        for action in ('deactivate', 'restore'):
            self.client.post(reverse('system_admin_employee_status_action', args=[self.employee.pk, action]))
            item.refresh_from_db()
            self.assertFalse(item.mechanic_office)
        self.assertTrue(item.is_active)

    def test_creation_prefers_work_position_and_honours_grant_choice(self):
        url = reverse('system_admin_employee_create')
        for i, level in enumerate(['field', 'senior', None]):
            data = dict(full_name='Учебный Механик', personnel_number='ADM-0' + str(i),
                        phone='+7900000220' + str(i), role=self.role.pk, mechanic_level=level or 'senior',
                        personnel_position=self.job.pk, personnel_department=self.dept.pk,
                        employment_type=Employee.EmploymentType.STAFF)
            if level:
                data['generate_access'] = 'on'
            response = self.client.post(url, data)
            self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
            created = Employee.objects.get(personnel_number=data['personnel_number'])
            if not level:
                self.assertFalse(created.accesses.exists())
                continue
            self.assertTrue(response.url.endswith('#mechanic-invite'))
            item = created.accesses.get(role=self.role)
            self.assertEqual(item.mechanic_office, level == 'senior')
            self.assertNotContains(self.client.get(response.url), item.access_code)

    def test_repeated_quick_grant_does_not_reset_an_activated_pin(self):
        item = self.issue('field')
        item.status, item.access_code = 'activated', '528791'
        item.save()
        self.client.post(self.reset, {'role': self.role.pk, 'mechanic_level': 'senior'})
        item.refresh_from_db()
        self.assertFalse(item.mechanic_office)
        self.assertEqual((item.status, item.access_code), ('activated', '528791'))

    def test_mechanic_option_shown_once_without_opening_other_apps(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="applications" value="mechanic"', count=1)
        body = page.content.decode()
        self.assertLess(body.index('name="applications" value="mechanic"'), body.index('Другие приложения'))
        self.assertNotContains(page, 'Скопировать для MAX')

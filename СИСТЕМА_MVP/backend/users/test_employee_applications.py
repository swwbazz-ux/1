from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from shifts.models import EmployeeShift
from .models import AdminActionLog, Employee, EmployeeAccess, EmployeeApplicationSettings, Role


@override_settings(ALLOWED_HOSTS=['testserver', 'admin.driverform.ru', 'driverform.ru'])
class EmployeeApplicationTests(TestCase):
    def setUp(self):
        self.roles = {
            code: Role.objects.get_or_create(code=code, defaults={'name': code})[0]
            for code in ('admin', 'employee_portal', 'dispatcher', 'manager', 'mechanic', 'oup', 'settlement_clerk')
        }
        owner = Employee.objects.create(full_name='Тест Администратор', phone='+79000006001', status='active')
        self.admin = EmployeeAccess.objects.create(employee=owner, role=self.roles['admin'],
                                                   status='activated', access_code='824169')
        self.person = Employee.objects.create(full_name='Тест Сотрудник', phone='+79000006002', status='active')
        self.access = EmployeeAccess.objects.create(employee=self.person, role=self.roles['employee_portal'],
                                                    status='activated', access_code='927516')
        self.card = reverse('system_admin_employee_detail', args=[self.person.pk])
        self.save = reverse('system_admin_employee_applications', args=[self.person.pk])
        self.staff = Client()
        self.login(self.client, self.admin)
        self.login(self.staff, self.access)

    def login(self, client, access):
        session = client.session
        session['employee_access_id'] = access.pk
        session.save()

    def panel(self):
        response = self.client.get(self.card, HTTP_HOST='admin.driverform.ru', secure=True)
        self.assertEqual(response.status_code, 200)
        return response.context['application_panel']

    def select(self, *codes, revision=None):
        data = {'revision': revision or self.panel()['revision'], 'applications': codes}
        response = self.client.post(self.save, data)
        self.assertRedirects(response, self.card, fetch_redirect_response=False)
        return response

    def pending(self):
        self.access.status = 'not_activated'
        self.access.primary_code_issued_at = timezone.now()
        self.access.save()
        self.person.status = 'not_activated'
        self.person.save()

    def test_existing_users_keep_access_and_staff_invitation_is_direct(self):
        self.assertEqual(self.client.get('/').url, '/system-admin/')
        self.assertContains(self.staff.get('/crew/'), 'data-board')
        self.pending()
        self.assertEqual([link['url'] for link in self.panel()['links']], ['https://www.driverform.ru/crew/'])
        response = self.client.get(self.card, HTTP_HOST='admin.driverform.ru', secure=True)
        self.assertContains(response, 'data-login-url="https://www.driverform.ru/crew/"')
        self.assertNotContains(response, 'data-login-url="https://www.driverform.ru/"')
        links = response.content.decode().split('data-app-links>')[1].split('data-app-dirty')[0]
        self.assertNotIn(self.person.phone, links)
        self.assertNotIn(self.access.access_code, links)
        self.assertFalse(EmployeeApplicationSettings.objects.exists())

    def test_revoke_denies_direct_links_and_return_to_history_without_killing_personal_login(self):
        self.select()
        with patch('assignments.crew_viewer_views.editions_for_day') as report:
            for path in ('/crew/', '/crew/history/?at=published'):
                self.assertContains(self.staff.get(path), 'Просмотр расстановки отключён', status_code=403)
                self.assertEqual(self.staff.head(path).status_code, 403)
            report.assert_not_called()
        self.assertNotContains(self.staff.get('/apps/'), 'href="/crew/"')
        self.assertEqual(self.staff.session['employee_access_id'], self.access.pk)
        self.assertContains(Client().get('/crew/'), 'data-crew-entry')
        self.assertNotEqual(Client().get('/crew/history/').status_code, 200)
        self.select('crew_viewer')
        self.assertContains(self.staff.get('/crew/history/'), 'data-board')
        self.assertEqual(self.staff.head('/crew/history/').status_code, 200)
        self.assertEqual(self.staff.get('/').url, '/crew/')
        self.assertNotContains(self.staff.get('/crew/'), 'aria-label="Мои приложения"')
        self.assertContains(self.staff.get('/apps/choose/'), 'href="/crew/"')
        self.assertFalse(self.person.accesses.filter(role__code='deputy_mining_manager').exists())

    def test_multiple_active_roles_and_individual_revocation(self):
        self.select('crew_viewer', 'dispatcher', 'manager', 'mechanic')
        apps = self.panel()
        self.assertEqual(apps['links'][0]['url'], 'https://driverform.ru/apps/choose/')
        self.assertEqual(apps['selected_count'], 4)
        self.assertEqual(self.staff.get('/').url, '/apps/choose/')
        self.assertContains(self.staff.get('/crew/'), 'aria-label="Мои приложения"')
        chooser = self.staff.get('/apps/choose/')
        for code in ('dispatcher', 'manager', 'mechanic'):
            self.assertContains(chooser, f'data-app-choose="{code}"')
        self.assertNotContains(chooser, 'data-app-choose="admin"')
        self.assertContains(chooser, 'href="/crew/"')
        other = self.person.accesses.get(role__code='dispatcher')
        self.assertEqual(other.access_code, self.access.access_code)
        self.assertEqual(self.staff.post('/apps/choose/', {'role_code': 'dispatcher'}).url, '/dispatcher/control/')
        self.assertEqual(self.staff.session['employee_access_id'], other.pk)
        self.select('manager', 'mechanic')
        other.refresh_from_db()
        self.assertFalse(other.is_active)
        self.assertNotEqual(self.staff.get('/dispatcher/control/').status_code, 200)
        self.staff = Client()
        self.login(self.staff, self.access)
        self.assertNotContains(self.staff.get('/apps/choose/'), 'href="/crew/"')
        self.assertNotContains(self.staff.get('/apps/choose/'), 'data-app-choose="dispatcher"')
        self.assertEqual(self.staff.post('/apps/choose/', {'role_code': 'dispatcher'}).url, '/apps/choose/')
        self.assertTrue(self.person.accesses.get(role__code='manager').is_active)
        self.select('dispatcher', 'manager', 'mechanic')
        other.refresh_from_db()
        self.assertTrue(other.is_active)
        self.assertEqual(self.person.accesses.filter(role__code='dispatcher').count(), 1)
        log = AdminActionLog.objects.filter(action_code='employee_applications_updated').latest('pk')
        self.assertEqual(log.actor_id, self.admin.employee_id)
        self.assertNotIn(self.access.access_code, log.new_value + log.old_value)

    def test_one_first_sign_in_activates_selected_roles_and_preserves_return_to_crew(self):
        self.pending()
        self.select('crew_viewer', 'dispatcher', 'manager')
        self.assertEqual(len(self.person.application_settings.activation_group), 3)
        guest = Client()
        start = guest.post('/crew/login/', {'phone': self.person.phone, 'action': 'continue'})
        self.assertEqual(start.url, '/crew/activate/')
        final = guest.post(start.url, {'new_access_code': '784206', 'confirm_access_code': '784206'})
        self.assertEqual(final.url, '/crew/')
        self.assertEqual(self.person.accesses.filter(status='activated', access_code='784206').count(), 3)
        self.assertContains(guest.get('/apps/choose/'), 'data-app-choose="dispatcher"')
        self.assertEqual(guest.get('/').url, '/apps/choose/')
        self.assertEqual(EmployeeApplicationSettings.objects.get().activation_group, {})
        guest = Client()
        login = guest.post('/', {'action': 'login', 'phone': self.person.phone, 'access_code': '784206'})
        self.assertEqual(login.url, '/apps/choose/')

    def test_reissued_or_disabled_access_is_not_activated_with_the_group(self):
        self.pending()
        self.select('crew_viewer', 'dispatcher', 'manager')
        self.person.accesses.filter(role__code='manager').update(primary_code_issued_at=timezone.now())
        self.person.accesses.filter(role__code='dispatcher').update(is_active=False, status='blocked')
        guest = Client()
        start = guest.post('/', {'phone': self.person.phone, 'action': 'continue'})
        final = guest.post(start.url, {'new_access_code': '784206', 'confirm_access_code': '784206'})
        self.assertEqual(final.url, '/crew/')
        self.assertEqual(self.person.accesses.filter(status='activated').count(), 1)
        self.assertEqual(self.person.accesses.get(role__code='dispatcher').status, 'blocked')

    def test_new_viewer_with_no_workplace_has_personal_sign_in(self):
        self.access.delete()
        self.select('crew_viewer')
        personal = self.person.accesses.get()
        self.assertEqual(personal.role.code, 'employee_portal')
        self.assertEqual(personal.status, 'not_activated')
        guest = Client()
        start = guest.post('/', {'phone': self.person.phone, 'action': 'continue'})
        final = guest.post(start.url, {'new_access_code': '784206', 'confirm_access_code': '784206'})
        self.assertEqual(final.url, '/crew/')

    def test_existing_role_can_be_left_with_only_crew_and_same_personal_pin(self):
        self.access.role = self.roles['dispatcher']
        self.access.save()
        self.select('crew_viewer')
        self.assertFalse(self.person.accesses.get(role__code='dispatcher').is_active)
        login = Client().post('/', {'action': 'login', 'phone': self.person.phone, 'access_code': self.access.access_code})
        self.assertEqual(login.url, '/crew/')

    def test_non_production_role_is_not_granted_by_installing_crew(self):
        self.select('crew_viewer')
        self.assertEqual(self.person.accesses.count(), 1)
        self.assertEqual(self.staff.post('/apps/choose/', {'role_code': 'manager'}).url, '/apps/choose/')
        self.assertEqual(self.staff.session['employee_access_id'], self.access.pk)

    def test_stale_selection_cannot_revoke_new_grant_or_grant_admin(self):
        version = self.panel()['revision']
        self.select('crew_viewer', 'dispatcher', revision=version)
        self.select('manager', revision=version)
        self.select('admin')
        self.select('contractor_dispatcher')
        self.client.post(self.save, {})
        self.assertEqual(self.person.accesses.count(), 2)
        self.assertTrue(self.person.accesses.get(role__code='dispatcher').is_active)
        self.assertTrue(self.person.application_settings.crew_allowed)

    def test_blocked_access_and_shift_prevent_partial_update(self):
        EmployeeAccess.objects.create(employee=self.person, role=self.roles['dispatcher'],
                                      is_active=False, status='blocked', blocked_at=timezone.now())
        self.select('dispatcher', 'manager')
        self.assertFalse(EmployeeApplicationSettings.objects.exists())
        EmployeeShift.objects.create(employee=self.person, shift_type='day', opened_at=timezone.now())
        self.select('manager')
        self.assertFalse(EmployeeApplicationSettings.objects.exists())
        self.assertFalse(self.person.accesses.filter(role__code='manager').exists())
        self.select()
        self.assertFalse(self.person.application_settings.crew_allowed)

    def test_only_admin_with_current_session_can_save(self):
        data = {'revision': self.panel()['revision'], 'applications': ['manager']}
        self.assertEqual(self.client.get(self.save).status_code, 405)
        for client in (Client(), self.staff):
            client.post(self.save, data)
        csrf = Client(enforce_csrf_checks=True)
        self.login(csrf, self.admin)
        self.assertEqual(csrf.post(self.save, data).status_code, 403)
        EmployeeAccess.objects.filter(pk=self.admin.pk).update(is_active=False)
        self.client.post(self.save, data)
        self.assertFalse(EmployeeApplicationSettings.objects.exists())
        self.assertEqual(self.person.accesses.count(), 1)

    def test_protected_card_rejects_new_roles(self):
        Employee.objects.filter(pk=self.person.pk).update(is_protected=True)
        self.assertFalse(self.panel()['editable'])
        self.select('manager')
        self.assertFalse(EmployeeApplicationSettings.objects.exists())

    def test_duplicate_phone_rejects_new_roles(self):
        Employee.objects.filter(pk=self.admin.employee_id).update(phone=self.person.phone)
        self.select('manager')
        self.assertFalse(EmployeeApplicationSettings.objects.exists())

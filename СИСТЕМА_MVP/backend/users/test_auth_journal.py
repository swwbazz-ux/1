from datetime import datetime, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib import admin
from django.db import IntegrityError
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .auth_journal import AUTH_CODES, DENIED, REASONS, SUCCESS, admin_actions
from .models import AdminActionLog, Employee, EmployeeAccess, Role
from .privacy_consent import PRIVACY_CONSENT_FIELD, PRIVACY_POLICY_VERSION
from .role_apps import ROLE_APPS


@override_settings(ALLOWED_HOSTS=['.driverform.ru', 'testserver'])
class AuthJournalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dispatcher = cls.make_access('dispatcher', 'Проверочный Пётр Сергеевич', '+7 900 000-01-02', '712639')
        cls.admin = cls.make_access('admin', 'Тестовый Администратор', '+79000000105', '582413')
        cls.url = reverse('system_admin_auth_journal')

    @staticmethod
    def make_access(role, name, phone, pin):
        return EmployeeAccess.objects.create(
            employee=Employee.objects.create(
                full_name=name, phone=phone, is_active=True, status=Employee.Status.ACTIVE,
            ),
            role=Role.objects.get_or_create(code=role, defaults={'name': role})[0],
            access_code=pin, status=EmployeeAccess.Status.ACTIVATED, is_active=True,
            activated_at=timezone.now(),
        )

    def attempts(self):
        return AdminActionLog.objects.filter(action_code__in=AUTH_CODES).order_by('pk')

    def login(self, access, *, host=None, pin=None, phone=None, action='login', client=None):
        return (client or self.client).post(reverse('login'), {
            'phone': phone or access.employee.phone,
            'access_code': access.access_code if pin is None else pin,
            'action': action,
        }, HTTP_HOST=(host or access.role.code) + '.driverform.ru',
            HTTP_USER_AGENT='Mozilla/5.0 (Windows NT 10.0) Chrome/120.0 private-marker')

    def test_phone_lookup_is_not_a_login_and_each_final_decision_is_recorded_once(self):
        access = self.dispatcher
        self.login(access, action='continue', pin='')
        self.assertFalse(self.attempts().exists())
        response = self.login(access, pin='165839', phone='8 (900) 000-01-02')
        self.assertContains(response, 'Телефон или пинкод указаны неверно')
        self.assertNotContains(response, REASONS['pin'])
        failed = self.attempts().get()
        self.assertEqual((failed.object_type, failed.action_code, failed.action),
                         ('dispatcher', DENIED, REASONS['pin']))
        self.assertEqual(failed.object_id, str(access.employee_id))
        self.assertEqual(failed.object_repr, access.employee.full_name)
        self.assertIsNone(failed.actor_id)
        self.assertEqual(failed.comment, 'Windows · Chrome')
        self.assertEqual(self.login(access).status_code, 302)
        self.assertEqual(self.attempts().count(), 2)
        accepted = self.attempts().last()
        self.assertEqual((accepted.action_code, accepted.actor_id), (SUCCESS, access.employee_id))
        stored = str(list(self.attempts().values()))
        for secret in ('165839', access.access_code, access.employee.phone, '79000000102', 'private-marker'):
            self.assertNotIn(secret, stored)

    def test_denial_reasons_and_unidentified_numbers(self):
        access = self.dispatcher
        for kwargs, expected in (
            ({'phone': 'abc', 'action': 'continue'}, 'bad_phone'),
            ({'phone': '+79000009876'}, 'unknown'),
            ({'pin': 'xyz'}, 'bad_format'),
            ({'host': 'admin'}, 'wrong_app'),
        ):
            with self.subTest(reason=expected):
                self.login(access, **kwargs)
                row = self.attempts().last()
                self.assertEqual(row.action, REASONS[expected])
                if expected == 'unknown':
                    self.assertEqual((row.object_id, row.object_repr), ('', '••• 9876'))
        EmployeeAccess.objects.filter(pk=access.pk).update(is_active=False, status=EmployeeAccess.Status.BLOCKED)
        self.login(access)
        self.assertEqual(self.attempts().last().action, REASONS['blocked'])
        Employee.objects.filter(pk=access.employee_id).update(is_active=False)
        self.login(access)
        self.assertEqual(self.attempts().last().action, REASONS['inactive'])

    def test_duplicate_phone_does_not_assign_a_failed_login_to_one_person(self):
        Employee.objects.create(full_name='Другая запись', phone='89000000102', status=Employee.Status.ACTIVE)
        self.login(self.dispatcher, pin='741286')
        row = self.attempts().get()
        self.assertEqual((row.object_id, row.actor_id, row.action), ('', None, REASONS['conflict']))

    def test_failed_journal_write_does_not_break_login_or_log_exception_details(self):
        with patch.object(AdminActionLog.objects, 'create', side_effect=IntegrityError('private-marker')):
            with self.assertLogs('users.auth_journal', level='ERROR') as log:
                self.assertEqual(self.login(self.dispatcher).status_code, 302)
        self.assertNotIn('private-marker', str(log.output))
        self.assertFalse(self.attempts().exists())
        self.assertEqual(self.client.session.get('employee_access_id'), self.dispatcher.pk)

    def test_access_control_and_filters_in_vladivostok_time(self):
        self.login(self.dispatcher, pin='763249')
        failed = self.attempts().get()
        after_midnight = timezone.make_aware(datetime(2026, 12, 20, 0, 12, 46))
        AdminActionLog.objects.filter(pk=failed.pk).update(created_at=after_midnight)
        self.assertNotContains(Client().get(self.url), failed.object_repr, status_code=302)
        self.login(self.dispatcher)
        self.assertNotContains(self.client.get(self.url), failed.object_repr, status_code=302)
        admin = Client(HTTP_HOST='admin.driverform.ru')
        self.assertEqual(self.login(self.admin, client=admin).status_code, 302)
        response = admin.get(self.url, {'app': 'dispatcher', 'q': 'проверочный', 'result': 'denied', 'stage': 'pin'})
        self.assertContains(response, 'Проверочный Пётр Сергеевич')
        self.assertContains(response, 'Горный диспетчер')
        self.assertContains(response, '00:12:46')
        self.assertContains(response, REASONS['pin'])
        self.assertNotContains(response, REASONS['ok'])
        self.assertEqual(response.context['counts'], {'total': 2, 'success': 1, 'denied': 1})
        self.assertIn('no-store', response['Cache-Control'])
        self.assertContains(admin.get(self.url, {'result': 'denied', 'day': '2026-12-20'}), REASONS['pin'])
        self.assertContains(admin.get(self.url, {'result': 'denied', 'day': '2026-12-19'}), 'Нет записей')
        self.assertContains(admin.get(self.url, {'day': '2026-02-31'}), 'Нет записей')
        self.assertContains(admin.get(self.url, {'stage': 'shift'}), 'Нет записей')
        self.assertContains(admin.get(self.url, {'app': 'dispatcher', 'result': 'success'}), REASONS['ok'])
        self.assertFalse(admin_actions().filter(pk=failed.pk).exists())
        main_log = admin.get(reverse('system_admin_logs'))
        self.assertContains(main_log, self.url)
        self.assertNotContains(main_log, REASONS['pin'])
        EmployeeAccess.objects.filter(pk=self.admin.pk).update(last_login_at=timezone.now() + timedelta(hours=1))
        self.assertIn(admin.get(self.url).status_code, (302, 403))

    def test_separate_signin_forms(self):
        for route, app in (
            ('timekeeper_login', 'timekeeper'),
            ('mining_master_tablet_login', 'master_tablet'),
            ('portal:login', 'portal'),
        ):
            with self.subTest(app=app):
                before = self.attempts().count()
                Client().post(reverse(route), {'phone': '+79000009876', 'access_code': '248765'})
                self.assertEqual(self.attempts().count(), before + 1)
                entry = self.attempts().last()
                self.assertEqual((entry.object_type, entry.action), (app, REASONS['unknown']))

    def test_denial_then_success_in_every_role_application(self):
        routes = {'settlement_clerk': 'clerk_login', 'timekeeper': 'timekeeper_login'}
        for i, app in enumerate(ROLE_APPS):
            with self.subTest(role=app.role_code):
                access = {'dispatcher': self.dispatcher, 'admin': self.admin}.get(app.role_code)
                if not access:
                    access = self.make_access(app.role_code, app.name, f'+790000002{i:02}', f'3461{i:02}')
                client = Client(HTTP_HOST=f'{app.subdomain}.driverform.ru')
                url = reverse(routes.get(app.role_code, 'login'))
                payload = {'phone': access.employee.phone, PRIVACY_CONSENT_FIELD: PRIVACY_POLICY_VERSION}
                client.post(url, {**payload, 'access_code': '457691'})
                client.post(url, {**payload, 'access_code': access.access_code})
                recorded = self.attempts().filter(object_type=app.role_code, object_id=str(access.employee_id))
                self.assertEqual(list(recorded.values_list('action_code', 'action')),
                                 [(DENIED, REASONS['pin']), (SUCCESS, REASONS['ok'])])

    def test_reauthentication_is_distinct_from_opening_a_shift(self):
        from trips.dispatcher_shift_commands import authenticate_dispatcher_shared_shift_start

        for code, result in (('621789', DENIED), (self.dispatcher.access_code, SUCCESS)):
            request = RequestFactory().post('/', {
                'reauth_phone': '9000000102', 'reauth_access_code': code, 'device_kind': 'shared',
            })
            request.session = self.client.session
            verified, _ = authenticate_dispatcher_shared_shift_start(request)
            self.assertEqual(bool(verified), result == SUCCESS)
            entry = self.attempts().last()
            self.assertEqual((entry.object_type, entry.action_code, entry.new_value), ('dispatcher', result, 'shift'))
        self.assertEqual(self.attempts().count(), 2)

    def test_first_activation_counts_only_submitted_new_pins(self):
        EmployeeAccess.objects.filter(pk=self.dispatcher.pk).update(
            status=EmployeeAccess.Status.NOT_ACTIVATED, activated_at=None, primary_code_issued_at=timezone.now(),
        )
        self.login(self.dispatcher, action='continue', pin='')
        self.assertFalse(self.attempts().exists())
        for confirm, result in (('169235', DENIED), ('316842', SUCCESS)):
            self.client.post(reverse('activate_access'), {
                'new_access_code': '316842', 'confirm_access_code': confirm,
            }, HTTP_HOST='dispatcher.driverform.ru')
            entry = self.attempts().last()
            self.assertEqual((entry.new_value, entry.action_code), ('activation', result))
        self.assertEqual(self.attempts().count(), 2)
        self.assertNotIn('316842', str(list(self.attempts().values())))

    def test_pagination_keeps_result_and_application(self):
        self.login(self.admin)
        AdminActionLog.objects.bulk_create([
            AdminActionLog(action_code=DENIED, action=REASONS['pin'], object_type='dispatcher',
                           new_value='pin', object_repr=f'Пример {i}')
            for i in range(41)
        ])
        response = self.client.get(self.url, {'app': 'dispatcher', 'result': 'denied', 'page': 2},
                                   HTTP_HOST='admin.driverform.ru')
        self.assertContains(response, 'Пример 0')
        self.assertNotContains(response, 'Пример 1')
        self.assertContains(response, 'app=dispatcher&amp;result=denied&amp;page=1')

    def test_expired_activation_is_distinct_from_a_bad_pin(self):
        for route, app in (('activate_access', 'dispatcher'), ('mining_master_tablet_activate', 'master_tablet')):
            with self.subTest(route=route):
                client = Client(HTTP_HOST='dispatcher.driverform.ru' if app == 'dispatcher' else 'testserver')
                client.get(reverse(route))
                before = self.attempts().count()
                client.post(reverse(route), {'new_access_code': '316842', 'confirm_access_code': '316842'})
                self.assertEqual(self.attempts().count(), before + 1)
                row = self.attempts().last()
                self.assertEqual((row.object_type, row.action, row.new_value),
                                 (app, REASONS['expired_session'], 'activation'))

    def test_old_log_and_excel_still_only_contain_admin_actions(self):
        self.login(self.dispatcher, pin='165839')
        self.login(self.admin)
        regular = AdminActionLog.objects.create(action='Изменена карточка', action_code='employee_edit')
        model_admin = admin.site.get_model_admin(AdminActionLog)
        visible = model_admin.get_queryset(RequestFactory().get('/'))
        self.assertTrue(visible.filter(pk=regular.pk).exists())
        self.assertFalse(visible.filter(action_code__in=AUTH_CODES).exists())
        response = self.client.get(reverse('system_admin_log_export'), HTTP_HOST='admin.driverform.ru')
        book = load_workbook(BytesIO(response.content), read_only=True)
        self.addCleanup(book.close)
        codes = [row[3] for row in book.active.values]
        self.assertIn('employee_edit', codes)
        self.assertTrue(set(AUTH_CODES).isdisjoint(codes))

    def test_portal_cooldown_does_not_blame_the_pin_and_device_is_normalized(self):
        client = Client(HTTP_USER_AGENT='Mozilla/5.0 (Android 13; wv) Chrome/99.0')
        url = reverse('portal:login')
        with patch('portal.login_security.time.time', return_value=1000.0):
            for pin in ('186273', self.dispatcher.access_code):
                client.post(url, {'phone': self.dispatcher.employee.phone, 'access_code': pin})
        with patch('portal.login_security.time.time', return_value=1005.0):
            client.post(url, {'phone': self.dispatcher.employee.phone, 'access_code': self.dispatcher.access_code})
        self.assertEqual(list(self.attempts().values_list('action', flat=True)),
                         [REASONS['pin'], REASONS['limit'], REASONS['ok']])
        self.assertEqual(self.attempts().last().comment, 'Android · WebView')

    def test_tablet_and_timekeeper_do_not_record_rejected_access_as_a_mistyped_pin(self):
        access = self.make_access('mining_master', 'Мастер Тестовый', '+79000000328', '512478')
        client = Client()
        client.post(reverse('mining_master_tablet_login'), {
            'phone': access.employee.phone, 'access_code': access.access_code,
        })
        self.assertEqual(self.attempts().get().object_type, 'master_tablet')
        self.assertEqual(self.attempts().get().action_code, SUCCESS)
        EmployeeAccess.objects.filter(pk=self.admin.pk).update(blocked_at=timezone.now())
        Client().post(reverse('timekeeper_login'), {
            'phone': self.admin.employee.phone, 'access_code': self.admin.access_code,
        })
        self.assertEqual(self.attempts().last().action, REASONS['blocked'])

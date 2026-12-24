import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .active_role import (
    ACTIVE_ROLE_CODE_SESSION_KEY,
    ACTIVE_ROLE_GENERATION_SESSION_KEY,
    ACTIVE_ROLE_SESSION_KEY,
)
from .application_connection import (
    connection_probe_summary,
    record_application_connection_evidence,
)
from .models import ActiveApplicationSession, ClientErrorReport, Employee, EmployeeAccess, NativePushDevice, Role
from .live_monitor import (
    PRESENCE_BACKGROUND,
    touch_application_session,
    application_presence_by_access_ids,
    application_presence_by_employee_ids,
)
from .live_monitor_views import application_session_heartbeat_view


QA_ROLE_HOSTS = {
    'qa-admin.driverform.ru': 'admin',
    'qa-driver.driverform.ru': 'driver',
    'qa-excavator.driverform.ru': 'excavator_operator',
}


@override_settings(ALLOWED_HOSTS=['testserver', '.localhost'])
class LiveMonitorPresenceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.driver_access = self._make_access(
            'Тестовый водитель',
            '+79990000301',
            'driver',
        )
        self.admin_access = self._make_access(
            'Тестовый администратор',
            '+79990000302',
            'admin',
        )
        self.excavator_access = self._make_access(
            'Тестовый экскаваторщик',
            '+79990000303',
            'excavator_operator',
        )
        self.driver = Client()
        self.excavator = Client()
        self.admin = Client()
        self._authorize(self.driver, self.driver_access)
        self._authorize(self.excavator, self.excavator_access)
        self._authorize(self.admin, self.admin_access)

    def tearDown(self):
        cache.clear()

    @staticmethod
    def _make_access(full_name, phone, role_code):
        employee = Employee.objects.create(
            full_name=full_name,
            phone=phone,
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        role, _ = Role.objects.get_or_create(
            code=role_code,
            defaults={'name': role_code, 'is_active': True},
        )
        logged_in_at = timezone.now()
        return EmployeeAccess.objects.create(
            employee=employee,
            role=role,
            access_code='301301',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
            activated_at=logged_in_at,
            last_login_at=logged_in_at,
        )

    @staticmethod
    def _authorize(client, access):
        session = client.session
        session['employee_access_id'] = access.pk
        session[ACTIVE_ROLE_SESSION_KEY] = access.pk
        session[ACTIVE_ROLE_GENERATION_SESSION_KEY] = access.last_login_at.isoformat()
        session[ACTIVE_ROLE_CODE_SESSION_KEY] = access.role.code
        session['device_kind'] = 'personal'
        session.save()

    def _monitor(self):
        return self.admin.get(reverse('system_admin_live_monitor'))

    def test_dispatcher_switching_pages_preserves_background_and_first_seen(self):
        dispatcher = Client()
        access = self._make_access('Диспетчер', '+79990000306', 'dispatcher')
        self._authorize(dispatcher, access)
        url = reverse('application_session_heartbeat')
        request = RequestFactory().get('/dispatcher/control/', HTTP_HOST='dispatcher.localhost')
        request.session = dispatcher.session
        self.assertTrue(touch_application_session(
            request, reported_path=request.path, presence_kind=PRESENCE_BACKGROUND,
        ))
        initial = ActiveApplicationSession.objects.get(access=access)
        self.assertIsNotNone(initial.background_seen_at)
        for path in ('/dispatcher/control/', '/dispatcher/catalog/', '/dispatcher/reports/'):
            response = dispatcher.post(url, {'path': path}, HTTP_HOST='dispatcher.localhost')
            self.assertEqual(response.status_code, 204)
            current = ActiveApplicationSession.objects.get(access=access)
            self.assertEqual(current.first_seen_at, initial.first_seen_at)
            self.assertEqual(current.background_seen_at, initial.background_seen_at)
            self.assertIsNotNone(current.foreground_seen_at)
            self.assertEqual(current.path, path)

    @staticmethod
    def _layout(**changes):
        return json.dumps(dict({
            'view': 'current', 'screen_w': 1536, 'screen_h': 960,
            'window_w': 1536, 'window_h': 870, 'scale': 125,
            'map_w': 1509, 'map_h': 605, 'bar_h': 50,
            'scroll_x': False, 'scroll_y': False, 'wrapped': False,
            'clipped': False, 'compact': False,
        }, **changes))

    def test_map_dimensions_follow_clerk_session_and_last_update_only(self):
        access = self._make_access('Тестовый делопроизводитель', '+79990000304', 'settlement_clerk')
        clerk = Client()
        self._authorize(clerk, access)
        url = reverse('application_session_heartbeat')

        def reports(**kwargs):
            output = StringIO()
            call_command('settlement_map_diagnostics', stdout=output, **kwargs)
            self.assertNotIn(clerk.session.session_key, output.getvalue())
            self.assertNotIn('Тестовый', output.getvalue())
            return json.loads(output.getvalue())

        with TemporaryDirectory() as folder, self.settings(PORTAL_PRIVATE_MEDIA_ROOT=Path(folder)):
            payload = {'path': reverse('settlement_map'), 'settlement_layout': self._layout()}
            self.assertEqual(clerk.post(url, payload).status_code, 204)
            self.assertEqual(reports()[0]['scale'], 125)
            self.assertEqual(reports(access_id=self.admin_access.pk), [])
            payload['settlement_layout'] = self._layout(
                view='next', window_w=1200, map_w=1170, scroll_y=True, wrapped=True, clipped=True,
            )
            self.assertEqual(clerk.post(url, payload).status_code, 204)
            self.assertEqual(clerk.post(url, {'path': payload['path']}).status_code, 204)
            rows = reports(access_id=access.pk)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['window_w'], 1200)
            response = self._monitor()
            self.assertContains(response, 'data-settlement-layout', count=1)
            for label in ('Следующий заезд', '1200 × 870 · 125%', 'Есть перенос', 'По вертикали', 'обрезан'):
                self.assertContains(response, label)
            self.assertNotIn(b'data-settlement-layout', clerk.get(reverse('system_admin_live_monitor')).content)
            self.assertEqual(self.admin.post(url, {
                'path': reverse('clerk_home'), 'settlement_layout': self._layout(scale=100),
            }).status_code, 204)
            self.assertEqual({row['role']: row['scale'] for row in reports()}, {
                'settlement_clerk': 125, 'admin': 100,
            })
            with patch('users.settlement_layout.timezone.now', return_value=timezone.now() + timedelta(days=2)):
                self.assertEqual(reports(), [])

    def test_map_layout_rejects_unexpected_data_without_affecting_presence(self):
        url = reverse('application_session_heartbeat')
        path = reverse('clerk_home')
        payload = {'path': path, 'settlement_layout': self._layout()}
        with patch('users.settlement_layout._store') as store:
            self.assertEqual(Client().post(url, payload).status_code, 401)
            self.assertEqual(self.driver.post(url, payload).status_code, 401)
            self.assertEqual(self.driver.post(url, dict(payload, path='/driver/')).status_code, 204)
            for raw in ('{', '[]', ' ' * 520 + self._layout(), self._layout(name='лишнее'),
                        self._layout(view='ввод'), self._layout(scale=True), self._layout(window_w=0),
                        self._layout(wrapped=1), self._layout(map_h=999999)):
                self.assertEqual(self.admin.post(url, dict(payload, settlement_layout=raw)).status_code, 204)
            store.assert_not_called()
            store.side_effect = OSError('cache unavailable')
            with self.assertLogs('users.settlement_layout', level='WARNING'):
                self.assertEqual(self.admin.post(url, payload).status_code, 204)
            self.assertEqual(self._monitor().status_code, 200)

    def test_admin_visiting_clerk_workplace_reports_own_role_and_actual_app(self):
        url = reverse('application_session_heartbeat')
        response = self.admin.post(url, {'path': reverse('clerk_home')})
        self.assertEqual(response.status_code, 204)
        presence = ActiveApplicationSession.objects.get(access=self.admin_access)
        self.assertEqual((presence.role_code, presence.app_code), ('admin', 'settlement_clerk'))
        self.assertEqual(presence.path, reverse('clerk_home'))
        self.assertEqual(self.driver.post(url, {'path': reverse('clerk_home')}).status_code, 401)
        self.assertEqual(self.admin.post(url, {'path': '/driver/'}).status_code, 401)

    def test_native_realtime_heartbeat_becomes_blue_background_presence(self):
        response = self.driver.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'driver'},
            HTTP_HOST='driver.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/driver/0.1.18',
        )
        self.assertEqual(response.status_code, 200)

        presence = ActiveApplicationSession.objects.get(access=self.driver_access)
        self.assertEqual(presence.client_kind, ActiveApplicationSession.ClientKind.ANDROID_APK)
        self.assertEqual(presence.client_version, '0.1.18')
        self.assertIsNotNone(presence.background_seen_at)
        self.assertIsNone(presence.foreground_seen_at)

        monitor = self._monitor()
        self.assertContains(monitor, 'Связь в фоне')
        self.assertContains(monitor, 'APK Android · 0.1.18')
        driver_card = next(
            card for card in monitor.context['app_cards']
            if card['app'].role_code == 'driver'
        )
        row = next(item for item in driver_card['rows'] if item['access'] == self.driver_access)
        self.assertFalse(row['is_online'])
        self.assertTrue(row['is_background'])
        self.assertEqual(driver_card['online_count'], 0)
        self.assertEqual(driver_card['background_count'], 1)

    def test_foreground_heartbeat_has_priority_over_background(self):
        self.driver.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'driver'},
            HTTP_HOST='driver.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/driver/0.1.18',
        )
        response = self.driver.post(
            reverse('application_session_heartbeat'),
            {
                'path': '/driver/',
                'client_kind': 'android_apk',
                'client_version': '0.1.18',
            },
            HTTP_HOST='driver.localhost',
        )
        self.assertEqual(response.status_code, 204)

        monitor = self._monitor()
        driver_card = next(
            card for card in monitor.context['app_cards']
            if card['app'].role_code == 'driver'
        )
        row = next(item for item in driver_card['rows'] if item['access'] == self.driver_access)
        self.assertTrue(row['is_online'])
        self.assertFalse(row['is_background'])
        self.assertContains(monitor, '<b class="is-online">Онлайн</b>', html=True)

    def test_excavator_apk_uses_the_same_background_presence_contract(self):
        response = self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='excavator.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.18',
        )
        self.assertEqual(response.status_code, 200)
        presence = ActiveApplicationSession.objects.get(access=self.excavator_access)
        self.assertEqual(presence.app_code, 'excavator_operator')
        self.assertEqual(presence.client_kind, ActiveApplicationSession.ClientKind.ANDROID_APK)
        self.assertIsNotNone(presence.background_seen_at)

    def test_web_heartbeat_persists_reported_pwa_or_safari_kind(self):
        for client_kind, expected_label in (
            ('android_pwa', 'PWA Android'),
            ('ios_pwa', 'PWA iPhone/iPad'),
            ('safari', 'Safari'),
        ):
            with self.subTest(client_kind=client_kind):
                cache.clear()
                ActiveApplicationSession.objects.all().delete()
                response = self.driver.post(
                    reverse('application_session_heartbeat'),
                    {'path': '/driver/', 'client_kind': client_kind},
                    HTTP_HOST='driver.localhost',
                )
                self.assertEqual(response.status_code, 204)
                presence = ActiveApplicationSession.objects.get(access=self.driver_access)
                self.assertEqual(presence.client_kind, client_kind)
                self.assertEqual(presence.get_client_kind_display(), expected_label)

    def test_legacy_session_without_presence_fields_remains_online_during_transition(self):
        session_key = self.driver.session.session_key
        ActiveApplicationSession.objects.create(
            session_key=session_key,
            access=self.driver_access,
            role_code='driver',
            app_code='driver',
            path='/driver/',
            last_seen_at=timezone.now() - timedelta(seconds=20),
        )
        monitor = self._monitor()
        driver_card = next(
            card for card in monitor.context['app_cards']
            if card['app'].role_code == 'driver'
        )
        row = next(item for item in driver_card['rows'] if item['access'] == self.driver_access)
        self.assertTrue(row['is_online'])
        self.assertFalse(row['is_background'])

    def test_ordinary_realtime_poll_does_not_claim_background_presence(self):
        response = self.driver.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'driver'},
            HTTP_HOST='driver.localhost',
            HTTP_USER_AGENT='Mozilla/5.0 (Linux; Android 14) Chrome/140 Mobile',
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ActiveApplicationSession.objects.exists())

    def test_observer_screen_cannot_refresh_phone_presence(self):
        request = RequestFactory().post(
            reverse('application_session_heartbeat'),
            {'path': '/excavator/work/', 'client_kind': 'browser'},
        )
        request.observer_mode = True

        response = application_session_heartbeat_view(request)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(ActiveApplicationSession.objects.exists())

    def test_background_heartbeat_has_recovery_allowance_beyond_foreground_window(self):
        now = timezone.now()
        ActiveApplicationSession.objects.create(
            session_key='background-recovery-window',
            access=self.driver_access,
            role_code='driver',
            app_code='driver',
            path='/driver/',
            last_seen_at=now - timedelta(seconds=120),
            background_seen_at=now - timedelta(seconds=120),
            client_kind=ActiveApplicationSession.ClientKind.ANDROID_APK,
            client_version='0.1.11',
        )
        presence = application_presence_by_access_ids(
            [self.driver_access.pk],
            now=now,
        )[self.driver_access.pk]
        self.assertFalse(presence['is_online'])
        self.assertTrue(presence['is_background'])
        self.assertEqual(presence['status_label'], 'Связь в фоне')

    def test_last_known_client_kind_and_version_remain_visible_after_disconnect(self):
        now = timezone.now()
        ActiveApplicationSession.objects.create(
            session_key='known-installed-client',
            access=self.excavator_access,
            role_code='excavator_operator',
            app_code='excavator_operator',
            path='/excavator/work/',
            last_seen_at=now - timedelta(days=2),
            foreground_seen_at=now - timedelta(days=2),
            client_kind=ActiveApplicationSession.ClientKind.ANDROID_APK,
            client_version='0.1.19',
        )
        presence = application_presence_by_employee_ids(
            [self.excavator_access.employee_id],
            now=now,
        )[self.excavator_access.employee_id]
        self.assertEqual(presence['status_code'], 'offline')
        self.assertEqual(presence['status_label'], 'Нет связи')
        self.assertEqual(
            presence['client_badges'],
            [{
                'kind': 'android_apk',
                'label': 'APK Android',
                'version': '0.1.19',
                'app_code': 'excavator_operator',
                'app_label': 'Экскаватор',
                'last_seen_at': now - timedelta(days=2),
            }],
        )

    def test_logged_in_employee_without_any_session_has_explicit_offline_presence(self):
        presence = application_presence_by_employee_ids(
            [self.driver_access.employee_id],
        )[self.driver_access.employee_id]
        self.assertEqual(presence['status_code'], 'offline')
        self.assertEqual(presence['status_label'], 'Нет связи')
        self.assertTrue(presence['has_logged_in'])
        self.assertEqual(presence['client_badges'], [])

    def test_employee_who_never_logged_in_is_visibly_distinct_from_offline(self):
        employee = Employee.objects.create(
            full_name='Новый сотрудник',
            phone='+79990000305',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=employee,
            role=self.driver_access.role,
            access_code='305305',
        )

        presence = application_presence_by_employee_ids([employee.pk])[employee.pk]

        self.assertEqual(presence['status_code'], 'not_registered')
        self.assertEqual(presence['status_label'], 'Не подключался')
        self.assertFalse(presence['has_logged_in'])
        self.assertIsNone(presence['last_seen_at'])
        self.assertEqual(presence['client_badges'], [])

    def test_access_presence_distinguishes_never_logged_in_from_offline(self):
        never_logged_in = EmployeeAccess.objects.create(
            employee=Employee.objects.create(
                full_name='Новый водитель',
                phone='+79990000306',
                status=Employee.Status.ACTIVE,
                is_active=True,
            ),
            role=self.driver_access.role,
            access_code='306306',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            is_active=True,
        )

        presence = application_presence_by_access_ids(
            [never_logged_in.pk, self.driver_access.pk]
        )

        self.assertEqual(presence[never_logged_in.pk]['status_code'], 'not_registered')
        self.assertEqual(presence[never_logged_in.pk]['status_label'], 'Не подключался')
        self.assertEqual(presence[self.driver_access.pk]['status_code'], 'offline')
        self.assertEqual(presence[self.driver_access.pk]['status_label'], 'Нет связи')

    def test_excavator_screen_version_follows_foreground_even_with_warm_cache(self):
        def send(version):
            data = {'path': '/excavator/work/', 'client_kind': 'android_apk', 'client_version': '0.1.37'}
            if version is not None:
                data['screen_version'] = version
            response = self.excavator.post(
                reverse('application_session_heartbeat'), data, HTTP_HOST='excavator.localhost',
            )
            self.assertEqual(response.status_code, 204)
            return ActiveApplicationSession.objects.get(access=self.excavator_access)

        for version in ('excavator-mobile-shell-v307', 'excavator-mobile-shell-v308'):
            row = send(version)
            self.assertEqual(row.screen_version, version)
            self.assertEqual(row.client_version, '0.1.37')
        seen = row.foreground_seen_at
        request = RequestFactory().get('/excavator/work/', HTTP_HOST='excavator.localhost')
        request.session = self.excavator.session
        self.assertTrue(touch_application_session(
            request, reported_path=request.path, presence_kind=PRESENCE_BACKGROUND,
            client_version='0.1.37', screen_version='excavator-mobile-shell-v999',
        ))
        row.refresh_from_db()
        self.assertEqual(row.foreground_seen_at, seen)
        self.assertEqual(row.screen_version, version)
        badge = application_presence_by_access_ids([row.access_id])[row.access_id]['client_badges'][0]
        self.assertEqual(badge['screen_version'], version)
        self.assertEqual(badge['screen_version_seen_at'], seen)
        self.assertIsNone(send(None).screen_version)
        send(version)
        self.assertIsNone(send('excavator-mobile-shell-v308 bogus').screen_version)

    def test_driver_version_tracks_each_applied_screen_only(self):
        def send(version):
            data = {'path': '/driver/', 'client_kind': 'android_apk', 'client_version': '0.1.36'}
            if version is not None:
                data['screen_version'] = version
            response = self.driver.post(reverse('application_session_heartbeat'), data, HTTP_HOST='driver.localhost')
            self.assertEqual(response.status_code, 204)
            return ActiveApplicationSession.objects.get(access=self.driver_access)

        for version in ('driver-mobile-shell-v404', 'driver-mobile-shell-v405'):
            row = send(version)
            self.assertEqual(row.screen_version, version)
            self.assertEqual(row.client_version, '0.1.36')
        seen = row.foreground_seen_at
        request = RequestFactory().get('/driver/', HTTP_HOST='driver.localhost')
        request.session = self.driver.session
        self.assertTrue(touch_application_session(
            request, reported_path=request.path, presence_kind=PRESENCE_BACKGROUND,
            client_version='0.1.36', screen_version='driver-mobile-shell-v999',
        ))
        row.refresh_from_db()
        self.assertEqual(row.foreground_seen_at, seen)
        self.assertEqual(row.screen_version, version)
        badge = application_presence_by_access_ids([row.access_id])[row.access_id]['client_badges'][0]
        self.assertEqual(badge['screen_version'], version)
        self.assertEqual(badge['screen_version_seen_at'], seen)
        for invalid in (None, 'driver-mobile-shell-v0', 'driver-mobile-shell-v405 bad', '0.1.36'):
            send(version)
            self.assertIsNone(send(invalid).screen_version)

    def test_waybill_receipts_are_scoped_and_idempotent(self):
        url = reverse('driver_waybill_result')
        data = {
            'access': str(self.driver_access.pk), 'event': 'a' * 32,
            'outcome': 'copied', 'version': 'driver-mobile-shell-v405',
            'shift': '0', 'at': str(int(timezone.now().timestamp() * 1000)),
        }

        def send(**overrides):
            return self.driver.post(url, {**data, **overrides}, HTTP_HOST='driver.localhost')

        for _ in range(2):
            response = send()
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response['X-Driver-Waybill-Event'], data['event'])
        row = ClientErrorReport.objects.get()
        self.assertEqual(row.employee_id, self.driver_access.employee_id)
        self.assertEqual(row.screen, 'waybill.copied.0.' + data['at'])
        self.assertEqual((row.user_agent, row.stack), ('', ''))
        self.assertEqual(send(outcome='manual').status_code, 409)
        self.assertEqual(send(access=str(self.admin_access.pk)).status_code, 403)
        self.assertEqual(self.excavator.post(
            url, {**data, 'access': self.excavator_access.pk}, HTTP_HOST='excavator.localhost',
        ).status_code, 403)
        for invalid in ({'text': 'not permitted'}, {'shift': '9999999'}, {'event': 'invalid'},
                        {'version': 'excavator-mobile-shell-v309'}, {'at': '1000000000000'},
                        {'outcome': 'sent_to_max'}):
            self.assertEqual(send(**invalid).status_code, 400)
        self.assertEqual(ClientErrorReport.objects.count(), 1)
        for i, outcome in enumerate(('selection', 'manual', 'copy_failed', 'build_failed', 'changed')):
            self.assertEqual(send(event=str(i) * 32, outcome=outcome).status_code, 204)
        self.assertEqual(ClientErrorReport.objects.count(), 6)
        self.assertEqual(self.driver.post(
            reverse('client_error_report'), {'source': row.source, 'message': 'spoof'},
            content_type='application/json', HTTP_HOST='driver.localhost',
        ).status_code, 400)
        self.assertEqual(ClientErrorReport.objects.count(), 6)

    def test_other_role_cannot_report_excavator_screen(self):
        response = self.driver.post(
            reverse('application_session_heartbeat'),
            {'path': '/driver/', 'screen_version': 'excavator-mobile-shell-v307'},
            HTTP_HOST='driver.localhost',
        )
        self.assertEqual(response.status_code, 204)
        self.assertIsNone(ActiveApplicationSession.objects.get(access=self.driver_access).screen_version)

    def test_foreground_heartbeat_records_connection_evidence_for_monitor(self):
        response = self.excavator.post(
            reverse('application_session_heartbeat'),
            {
                'path': '/excavator/work/',
                'client_kind': 'android_apk',
                'client_version': '0.1.28',
                'installation_id': 'android-11111111-2222-3333-4444-555555555555',
                'connection_state': 'ok',
                'applied_version': '710',
                'pending_version': '0',
                'rtt_ms': '84',
                'probe_capable': '1',
            },
            HTTP_HOST='excavator.localhost',
        )
        self.assertEqual(response.status_code, 204)

        presence = application_presence_by_access_ids(
            [self.excavator_access.pk]
        )[self.excavator_access.pk]
        connection = presence['connection']
        self.assertEqual(connection['health_code'], 'healthy')
        self.assertEqual(connection['channel'], 'foreground')
        self.assertEqual(connection['installation_short'], '55555555')
        self.assertEqual(connection['applied_version'], 710)
        self.assertEqual(connection['rtt_ms'], 84)
        self.assertTrue(connection['probe_capable'])

        monitor = self._monitor()
        self.assertContains(monitor, 'Обмен подтверждён')
        self.assertContains(monitor, '84 мс')
        self.assertContains(monitor, 'v710')

    def test_invalid_connection_evidence_is_bounded_and_sanitized(self):
        response = self.driver.post(
            reverse('application_session_heartbeat'),
            {
                'path': '/driver/',
                'installation_id': '<script>alert(1)</script>',
                'connection_state': 'perfect',
                'applied_version': '-1',
                'rtt_ms': '999999999',
            },
            HTTP_HOST='driver.localhost',
        )
        self.assertEqual(response.status_code, 204)
        connection = application_presence_by_access_ids(
            [self.driver_access.pk]
        )[self.driver_access.pk]['connection']
        self.assertEqual(connection['installation_id'], '')
        self.assertEqual(connection['connection_state'], 'unknown')
        self.assertIsNone(connection['applied_version'])
        self.assertIsNone(connection['rtt_ms'])
        self.assertEqual(connection['health_label'], 'Сервер ответил, данных мало')
        self.assertEqual(connection['pending_label'], 'нет данных об очереди')

    def test_headerless_native_poll_does_not_erase_rich_connection_evidence(self):
        rich = self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='excavator.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.29',
            HTTP_X_APP_INSTALLATION_ID='android-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            HTTP_X_APP_CONNECTION_STATE='ok',
            HTTP_X_APP_OBSERVED_VERSION='711',
            HTTP_X_APP_HEARTBEAT_RTT_MS='72',
            HTTP_X_APP_PRESENCE_PROBE_CAPABLE='1',
        )
        self.assertEqual(rich.status_code, 200)

        plain = self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='excavator.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.29',
        )
        self.assertEqual(plain.status_code, 200)

        connection = application_presence_by_access_ids(
            [self.excavator_access.pk]
        )[self.excavator_access.pk]['connection']
        self.assertEqual(connection['installation_short'], 'eeeeeeee')
        self.assertEqual(connection['connection_state'], 'ok')
        self.assertEqual(connection['observed_version'], 711)
        self.assertEqual(connection['rtt_ms'], 72)
        self.assertTrue(connection['probe_capable'])

    def test_newer_browser_evidence_does_not_hide_capable_apk(self):
        now = timezone.now()
        ActiveApplicationSession.objects.create(
            session_key='capable-apk-session',
            access=self.excavator_access,
            role_code='excavator_operator',
            app_code='excavator_operator',
            path='/excavator/work/',
            last_seen_at=now - timedelta(seconds=1),
            background_seen_at=now - timedelta(seconds=1),
            client_kind=ActiveApplicationSession.ClientKind.ANDROID_APK,
        )
        ActiveApplicationSession.objects.create(
            session_key='newer-browser-session',
            access=self.excavator_access,
            role_code='excavator_operator',
            app_code='excavator_operator',
            path='/excavator/work/',
            last_seen_at=now,
            foreground_seen_at=now,
            client_kind=ActiveApplicationSession.ClientKind.BROWSER,
        )
        record_application_connection_evidence(
            session_key='capable-apk-session',
            access_id=self.excavator_access.pk,
            app_code='excavator_operator',
            evidence={
                'present': True,
                'installation_id': 'android-11111111-2222-3333-4444-555555555555',
                'channel': 'background',
                'connection_state': 'ok',
                'probe_capable': True,
            },
            now=now - timedelta(seconds=1),
        )
        record_application_connection_evidence(
            session_key='newer-browser-session',
            access_id=self.excavator_access.pk,
            app_code='excavator_operator',
            evidence={
                'present': True,
                'installation_id': 'web-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
                'channel': 'foreground',
                'connection_state': 'ok',
                'probe_capable': False,
            },
            now=now,
        )

        connection = application_presence_by_access_ids(
            [self.excavator_access.pk],
            now=now,
        )[self.excavator_access.pk]['connection']

        self.assertEqual(connection['channel'], 'foreground')
        self.assertEqual(connection['installation_short'], 'eeeeeeee')
        self.assertTrue(connection['probe_capable'])

    @override_settings(
        # `testserver` нужен, потому что экран наблюдения открывается общим
        # помощником без явного адреса. Без него Django отвергает этот запрос
        # как чужой узел, и тест падает уже после подтверждения пробы.
        ALLOWED_HOSTS=[*QA_ROLE_HOSTS, 'testserver'],
        ROLE_APP_HOST_ALIASES=QA_ROLE_HOSTS,
    )
    @patch('users.native_push.notify_employee_devices', return_value=1)
    def test_admin_probe_is_acknowledged_by_matching_native_heartbeat(self, notify):
        NativePushDevice.objects.create(
            employee=self.excavator_access.employee,
            token='test-excavator-token',
            app_id='ru.copperresources.excavator',
        )
        capability = self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='qa-excavator.driverform.ru',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.29',
            HTTP_X_APP_INSTALLATION_ID='android-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            HTTP_X_APP_CONNECTION_STATE='ok',
            HTTP_X_APP_PRESENCE_PROBE_CAPABLE='1',
        )
        self.assertEqual(capability.status_code, 200)
        response = self.admin.post(
            reverse('system_admin_probe_connection', args=[self.excavator_access.pk]),
            HTTP_HOST='qa-admin.driverform.ru',
        )
        self.assertRedirects(response, reverse('system_admin_live_monitor'))
        probe = connection_probe_summary(
            access_id=self.excavator_access.pk,
            app_code='excavator_operator',
        )
        self.assertEqual(probe['status'], 'sent')
        notify.assert_called_once()

        heartbeat = self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            # Тест сам переводит ALLOWED_HOSTS на стендовые адреса QA, поэтому
            # и пульс должен идти с того же адреса. Со старым excavator.localhost
            # Django отвергал запрос как чужой узел, и проверка падала на 400,
            # не дойдя до самой подтверждаемой пробы.
            HTTP_HOST='qa-excavator.driverform.ru',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.28',
            HTTP_X_APP_INSTALLATION_ID='android-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            HTTP_X_APP_CONNECTION_STATE='ok',
            HTTP_X_APP_OBSERVED_VERSION='710',
            HTTP_X_APP_HEARTBEAT_RTT_MS='91',
            HTTP_X_APP_PRESENCE_PROBE=probe['probe_id'],
            HTTP_X_APP_PRESENCE_PROBE_CAPABLE='1',
        )
        self.assertEqual(heartbeat.status_code, 200)

        acknowledged = connection_probe_summary(
            access_id=self.excavator_access.pk,
            app_code='excavator_operator',
        )
        self.assertEqual(acknowledged['status'], 'acknowledged')
        self.assertEqual(
            acknowledged['installation_id'],
            'android-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
        )
        monitor = self._monitor()
        self.assertContains(monitor, 'APK ответил')

    @patch('users.native_push.notify_employee_devices', return_value=0)
    def test_admin_probe_reports_missing_push_channel_without_claiming_success(self, notify):
        capability = self.driver.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'driver'},
            HTTP_HOST='driver.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/driver/0.1.31',
            HTTP_X_APP_INSTALLATION_ID='android-bbbbbbbb-cccc-dddd-eeee-ffffffffffff',
            HTTP_X_APP_CONNECTION_STATE='ok',
            HTTP_X_APP_PRESENCE_PROBE_CAPABLE='1',
        )
        self.assertEqual(capability.status_code, 200)
        response = self.admin.post(
            reverse('system_admin_probe_connection', args=[self.driver_access.pk]),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'нет доступного push-канала')
        probe = connection_probe_summary(
            access_id=self.driver_access.pk,
            app_code='driver',
        )
        self.assertEqual(probe['status'], 'unavailable')
        notify.assert_called_once()

    @patch('users.native_push.notify_employee_devices')
    def test_fast_probe_ack_is_not_overwritten_by_sender(self, notify):
        NativePushDevice.objects.create(
            employee=self.excavator_access.employee,
            token='fast-ack-token',
            app_id='ru.copperresources.excavator',
        )
        capability = self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='excavator.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.29',
            HTTP_X_APP_INSTALLATION_ID='android-cccccccc-dddd-eeee-ffff-000000000000',
            HTTP_X_APP_CONNECTION_STATE='ok',
            HTTP_X_APP_PRESENCE_PROBE_CAPABLE='1',
        )
        self.assertEqual(capability.status_code, 200)

        def acknowledge(_employee, **kwargs):
            record_application_connection_evidence(
                session_key=self.excavator.session.session_key,
                access_id=self.excavator_access.pk,
                app_code='excavator_operator',
                evidence={
                    'present': True,
                    'installation_id': 'android-cccccccc-dddd-eeee-ffff-000000000000',
                    'channel': 'background',
                    'connection_state': 'ok',
                    'probe_id': kwargs['extra_data']['probe_id'],
                    'probe_capable': True,
                },
            )
            return 1

        notify.side_effect = acknowledge
        response = self.admin.post(
            reverse('system_admin_probe_connection', args=[self.excavator_access.pk])
        )
        self.assertRedirects(response, reverse('system_admin_live_monitor'))
        probe = connection_probe_summary(
            access_id=self.excavator_access.pk,
            app_code='excavator_operator',
        )
        self.assertEqual(probe['status'], 'acknowledged')
        self.assertEqual(notify.call_args.kwargs['max_devices'], 2)
        self.assertEqual(notify.call_args.kwargs['request_timeout_seconds'], 3)
        self.assertTrue(notify.call_args.kwargs['stop_after_first_success'])
        self.assertFalse(notify.call_args.kwargs['penalize_transient_failures'])

    @patch('users.native_push.notify_employee_devices', return_value=1)
    def test_probe_cooldown_reuses_active_challenge(self, notify):
        NativePushDevice.objects.create(
            employee=self.excavator_access.employee,
            token='cooldown-token',
            app_id='ru.copperresources.excavator',
        )
        self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='excavator.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.29',
            HTTP_X_APP_INSTALLATION_ID='android-dddddddd-eeee-ffff-0000-111111111111',
            HTTP_X_APP_CONNECTION_STATE='ok',
            HTTP_X_APP_PRESENCE_PROBE_CAPABLE='1',
        )
        url = reverse('system_admin_probe_connection', args=[self.excavator_access.pk])
        self.admin.post(url)
        first = connection_probe_summary(
            access_id=self.excavator_access.pk,
            app_code='excavator_operator',
        )
        self.admin.post(url)
        second = connection_probe_summary(
            access_id=self.excavator_access.pk,
            app_code='excavator_operator',
        )

        self.assertEqual(first['probe_id'], second['probe_id'])
        self.assertEqual(notify.call_count, 1)

    @patch('users.native_push.notify_employee_devices')
    def test_legacy_apk_cannot_start_probe_until_capability_is_reported(self, notify):
        NativePushDevice.objects.create(
            employee=self.excavator_access.employee,
            token='legacy-apk-token',
            app_id='ru.copperresources.excavator',
        )
        self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='excavator.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.28',
        )

        monitor = self._monitor()
        self.assertContains(monitor, 'APK требует обновления')
        self.assertNotContains(monitor, '>Проверить APK<', html=True)
        response = self.admin.post(
            reverse('system_admin_probe_connection', args=[self.excavator_access.pk]),
            follow=True,
        )
        self.assertContains(response, 'ещё не поддерживает адресную проверку')
        notify.assert_not_called()

    def test_rustore_only_device_is_not_advertised_as_fcm_probe_channel(self):
        NativePushDevice.objects.create(
            employee=self.excavator_access.employee,
            provider=NativePushDevice.Provider.RUSTORE,
            token='rustore-only-token',
            app_id='ru.copperresources.excavator',
        )
        self.excavator.get(
            reverse('operational_state_version'),
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='excavator.localhost',
            HTTP_USER_AGENT='CopperResourcesNative/excavator/0.1.29',
            HTTP_X_APP_INSTALLATION_ID='android-eeeeeeee-ffff-0000-1111-222222222222',
            HTTP_X_APP_CONNECTION_STATE='ok',
            HTTP_X_APP_PRESENCE_PROBE_CAPABLE='1',
        )

        monitor = self._monitor()
        self.assertContains(monitor, 'push не зарегистрирован')
        self.assertNotContains(monitor, '>Проверить APK<', html=True)

    def test_employee_register_and_admin_entry_use_shared_presence_component(self):
        ActiveApplicationSession.objects.create(
            session_key='shared-component-client',
            access=self.driver_access,
            role_code='driver',
            app_code='driver',
            path='/driver/',
            last_seen_at=timezone.now(),
            background_seen_at=timezone.now(),
            client_kind=ActiveApplicationSession.ClientKind.ANDROID_APK,
            client_version='0.1.11',
        )
        employees = self.admin.get(reverse('system_admin_employees'))
        enter = self.admin.get(reverse('system_admin_enter_employee'))
        employee_card = self.admin.get(
            reverse('system_admin_employee_detail', args=[self.driver_access.employee_id])
        )
        for response in (employees, enter, employee_card):
            with self.subTest(path=response.request['PATH_INFO']):
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'data-application-presence="background"')
                self.assertContains(response, 'Связь в фоне')
                self.assertContains(response, 'APK Android · 0.1.11')

    def test_oup_employee_register_uses_the_same_presence_component(self):
        oup_access = self._make_access(
            'Тестовый специалист ОУП',
            '+79990000304',
            'oup',
        )
        oup = Client()
        self._authorize(oup, oup_access)
        ActiveApplicationSession.objects.create(
            session_key='oup-visible-driver-client',
            access=self.driver_access,
            role_code='driver',
            app_code='driver',
            path='/driver/',
            last_seen_at=timezone.now(),
            foreground_seen_at=timezone.now(),
            client_kind=ActiveApplicationSession.ClientKind.ANDROID_PWA,
        )
        response = oup.get(reverse('oup_employees'), HTTP_HOST='oup.localhost')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-application-presence="online"')
        self.assertContains(response, 'PWA Android')

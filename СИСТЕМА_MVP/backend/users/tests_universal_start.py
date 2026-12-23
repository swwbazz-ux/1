"""Общий вход /start/: что человек видит после ввода номера.

Две вещи, на которых страница врала совмещающему роли: обещала завести пинкод
тому, у кого он уже есть, и вываливала все приложения одним списком.
"""

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from PIL import Image
from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Employee, EmployeeAccess, Role
from .role_apps import ENTRY_SCREEN_BROWSER_BAR


ANDROID_USER_AGENT = (
    'Mozilla/5.0 (Linux; Android 14; Pixel 8) '
    'AppleWebKit/537.36 Chrome/127.0 Mobile Safari/537.36'
)
IPHONE_USER_AGENT = (
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) '
    'AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1'
)
DESKTOP_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 Chrome/127.0 Safari/537.36'
)


def make_role(code, name):
    role, _ = Role.objects.get_or_create(code=code, defaults={'name': name, 'is_active': True})
    if not role.is_active:
        role.is_active = True
        role.save(update_fields=['is_active'])
    return role


@override_settings(ALLOWED_HOSTS=['testserver', '.testserver'])
class UniversalStartTests(TestCase):
    phone = '+79990000071'

    def setUp(self):
        self.media_directory = TemporaryDirectory()
        self.addCleanup(self.media_directory.cleanup)
        self.media_override = override_settings(MEDIA_ROOT=self.media_directory.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.employee = Employee.objects.create(
            full_name='Многоролев Модест Модестович',
            phone=self.phone,
            status=Employee.Status.ACTIVE,
            is_active=True,
        )

    def add_access(self, code, name, *, status=EmployeeAccess.Status.ACTIVATED,
                   access_code='170001', last_login_at=None):
        return EmployeeAccess.objects.create(
            employee=self.employee,
            role=make_role(code, name),
            access_code=access_code,
            status=status,
            is_active=True,
            activated_at=timezone.now(),
            last_login_at=last_login_at,
        )

    def add_apk(self, relative_path):
        apk_path = Path(self.media_directory.name) / relative_path
        apk_path.parent.mkdir(parents=True, exist_ok=True)
        apk_path.write_bytes(b'test apk placeholder')

    def add_android_release(self, profile, *, version_code, version_name):
        self.add_apk(f'apk/{profile}-{version_name}.apk')
        manifest_path = Path(self.media_directory.name) / f'apk/{profile}-update.json'
        manifest_path.write_text(
            json.dumps({
                'schemaVersion': 1,
                'profile': profile,
                'versionCode': version_code,
                'versionName': version_name,
            }),
            encoding='utf-8',
        )

    def add_driver_release(self, *, version_code=12, version_name='0.1.10'):
        self.add_android_release(
            'driver', version_code=version_code, version_name=version_name,
        )

    def add_excavator_release(self, *, version_code=24, version_name='0.1.18'):
        self.add_android_release(
            'excavator', version_code=version_code, version_name=version_name,
        )

    def post(self, *, user_agent='', follow=True):
        return self.client.post(
            reverse('universal_start'),
            {'phone': self.phone},
            HTTP_USER_AGENT=user_agent,
            follow=follow,
        )

    def test_browser_bar_matches_the_shared_dark_background(self):
        response = self.client.get(reverse('universal_start'))

        self.assertContains(
            response,
            f'<meta name="theme-color" content="{ENTRY_SCREEN_BROWSER_BAR}">',
            count=1,
        )

    def test_start_has_canonical_social_metadata_and_new_og_image(self):
        response = self.client.get(reverse('universal_start'))
        html = response.content.decode('utf-8')
        image_url = 'https://driverform.ru/static/img/share/og-start-v5.jpg'

        expected_tags = (
            f'<meta property="og:image" content="{image_url}">',
            f'<meta property="og:image:secure_url" content="{image_url}">',
            '<meta property="og:image:type" content="image/jpeg">',
            '<meta property="og:image:width" content="1200">',
            '<meta property="og:image:height" content="630">',
            f'<meta name="twitter:image" content="{image_url}">',
        )
        for tag in expected_tags:
            with self.subTest(tag=tag):
                self.assertIn(tag, html)

        image_path = (
            Path(settings.BASE_DIR)
            / 'static'
            / 'img'
            / 'share'
            / 'og-start-v5.jpg'
        )
        with Image.open(image_path) as image:
            self.assertEqual(image.format, 'JPEG')
            self.assertEqual(image.mode, 'RGB')
            self.assertEqual(image.size, (1200, 630))
        self.assertLess(image_path.stat().st_size, 600 * 1024)

    def test_start_form_keeps_same_origin_csrf_evidence(self):
        client = Client(enforce_csrf_checks=True)
        form = client.get(reverse('universal_start'), secure=True)
        html = form.content.decode('utf-8')
        csrf_token = re.search(
            r'name="csrfmiddlewaretoken" value="([^"]+)"',
            html,
        ).group(1)

        self.assertEqual(form.headers['Referrer-Policy'], 'same-origin')
        self.assertIn('csrftoken', client.cookies)

        accepted = client.post(
            reverse('universal_start'),
            {'phone': '+79990000999', 'csrfmiddlewaretoken': csrf_token},
            secure=True,
            HTTP_ORIGIN='https://testserver',
        )
        rejected = client.post(
            reverse('universal_start'),
            {'phone': '+79990000999', 'csrfmiddlewaretoken': csrf_token},
            secure=True,
            HTTP_ORIGIN='null',
        )

        self.assertEqual(accepted.status_code, 303)
        self.assertNotIn('phone=', accepted.headers['Location'])
        self.assertEqual(rejected.status_code, 403)

    def test_lookup_uses_opaque_post_redirect_get_result(self):
        self.add_access('driver', 'Водитель самосвала')

        submitted = self.post(user_agent=ANDROID_USER_AGENT, follow=False)

        self.assertEqual(submitted.status_code, 303)
        location = submitted.headers['Location']
        parsed = urlparse(location)
        result_tokens = parse_qs(parsed.query).get('result', [])
        self.assertEqual(parsed.path, reverse('universal_start'))
        self.assertEqual(len(result_tokens), 1)
        self.assertRegex(result_tokens[0], r'^[A-Za-z0-9_-]{43}$')
        self.assertNotIn('phone', location)
        self.assertNotIn('79990000071', location)

        first = self.client.get(location, HTTP_USER_AGENT=ANDROID_USER_AGENT)
        reloaded = self.client.get(location, HTTP_USER_AGENT=ANDROID_USER_AGENT)

        for response in (first, reloaded):
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context['found'])
            self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
            self.assertContains(response, 'Водитель самосвала')

    def test_parallel_lookup_results_do_not_overwrite_each_other(self):
        self.add_access('driver', 'Водитель самосвала')
        other = Employee.objects.create(
            full_name='Другой Водитель Водителевич',
            phone='+79990000072',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=other,
            role=make_role('driver', 'Водитель самосвала'),
            access_code='170002',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
            activated_at=timezone.now(),
        )

        first = self.post(follow=False)
        second = self.client.post(
            reverse('universal_start'),
            {'phone': '+79990000072'},
        )

        self.assertNotEqual(first.headers['Location'], second.headers['Location'])
        for location, employee_name in (
            (first.headers['Location'], self.employee.full_name),
            (second.headers['Location'], other.full_name),
        ):
            response = self.client.get(location)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context['found'])
            self.assertContains(response, employee_name)

    @patch('users.start_views.cache.add', side_effect=RuntimeError('cache down'))
    def test_cache_failure_redirects_to_clean_form_without_post_result(self, _add):
        self.add_access('driver', 'Водитель самосвала')

        response = self.post(follow=False)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['Location'], reverse('universal_start'))
        self.assertNotIn('phone', response.headers['Location'])

    def test_start_rejects_methods_other_than_get_and_post(self):
        response = self.client.put(reverse('universal_start'))

        self.assertEqual(response.status_code, 405)

    def test_missing_result_redirects_to_clean_same_origin_form(self):
        missing = self.client.get(
            f'{reverse("universal_start")}?result={"x" * 43}',
        )

        self.assertEqual(missing.status_code, 303)
        self.assertEqual(missing.headers['Location'], reverse('universal_start'))
        self.assertNotIn('phone', missing.headers['Location'])

        form = self.client.get(missing.headers['Location'])
        self.assertEqual(form.status_code, 200)
        self.assertEqual(form.headers['Referrer-Policy'], 'same-origin')
        self.assertContains(form, 'name="csrfmiddlewaretoken"')

    def test_unknown_phone_keeps_the_shared_dark_browser_bar(self):
        response = self.client.post(
            reverse('universal_start'),
            {'phone': '+79990000999'},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="phone-not-found"')
        self.assertContains(response, 'Номер не найден')
        self.assertContains(
            response,
            f'<meta name="theme-color" content="{ENTRY_SCREEN_BROWSER_BAR}">',
            count=1,
        )

    def test_person_with_a_working_code_is_not_promised_a_new_one(self):
        self.add_access('driver', 'Водитель самосвала')
        response = self.post()
        self.assertTrue(response.context['has_working_code'])
        self.assertNotContains(response, 'Пинкод придумаете при первом входе')

    def test_person_without_a_code_sees_the_same_launch_choice(self):
        self.add_access(
            'driver', 'Водитель самосвала',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            access_code='000000',
        )
        response = self.post()
        self.assertFalse(response.context['has_working_code'])
        self.assertContains(response, 'Выберите способ запуска приложения')
        self.assertNotContains(response, 'Пинкод придумаете при первом входе')

    def test_apps_are_shown_as_icon_tiles(self):
        self.add_access('driver', 'Водитель самосвала')
        response = self.post()
        self.assertEqual(len(response.context['apps']), 1)
        self.assertContains(response, 'start-screen__apps')
        self.assertContains(response, response.context['apps'][0]['app'].icon_192_url)

    def test_all_apps_are_shown(self):
        """Раньше список обрезался: кнопки в столбик занимали несколько
        экранов. Плитки в два столбца помещаются, прятать нечего."""
        for code, name in (
            ('driver', 'Водитель самосвала'),
            ('excavator_operator', 'Машинист экскаватора'),
            ('mining_master', 'Горный мастер'),
            ('dispatcher', 'Диспетчер'),
            ('oup', 'Специалист ОУП'),
        ):
            self.add_access(code, name)
        response = self.post()
        self.assertEqual(len(response.context['apps']), 5)

    def test_recently_used_app_comes_first(self):
        now = timezone.now()
        self.add_access('driver', 'Водитель самосвала')
        self.add_access('mining_master', 'Горный мастер', last_login_at=now)
        response = self.post()
        self.assertEqual(response.context['apps'][0]['app'].role_code, 'mining_master')

    def test_public_catalog_uses_current_release_without_login(self):
        self.add_driver_release()
        self.add_excavator_release()
        catalog = reverse('app_catalog')
        response = self.client.get(catalog)
        self.assertContains(response, 'class="app-catalog-download"', count=2)
        self.assertContains(response, 'href="/media/apk/driver-0.1.10.apk" download')
        self.assertContains(response, 'href="/media/apk/excavator-0.1.18.apk" download')

        self.add_driver_release(version_code=13, version_name='0.1.11')
        response = self.client.get(catalog)
        self.assertContains(response, 'href="/media/apk/driver-0.1.11.apk" download')
        self.assertContains(response, 'href="/media/apk/excavator-0.1.18.apk" download')
        self.assertNotContains(response, '/media/apk/driver-0.1.10.apk')
        self.assertIn('no-cache', response.headers['Cache-Control'])

    @override_settings(ALLOWED_HOSTS=['driverform.ru', 'www.driverform.ru', '127.0.0.1'])
    def test_clerk_catalog_card_opens_on_the_install_origin(self):
        self.add_driver_release()
        self.add_excavator_release()
        catalog = reverse('app_catalog')
        clerk_home = reverse('clerk_home')
        public_url = f'https://www.driverform.ru{clerk_home}'
        qr_url = '/static/img/pwa/qr/settlement_clerk-www.png'

        response = self.client.get(catalog, HTTP_HOST='driverform.ru', secure=True)
        self.assertContains(response, 'data-app-name="Делопроизводитель"')
        self.assertContains(response, 'href="?app=settlement_clerk#connect"')
        self.assertContains(response, f'data-app-url="{public_url}"')
        self.assertContains(response, f'data-app-qr-target="{public_url}"')
        self.assertContains(response, f'data-app-qr="{qr_url}"')

        selected = self.client.get(catalog, {'app': 'settlement_clerk'}, HTTP_HOST='127.0.0.1:8000')
        self.assertEqual(selected.context['selected_app']['role_code'], 'settlement_clerk')
        self.assertContains(selected, f'data-dialog-open href="http://127.0.0.1:8000{clerk_home}"')
        self.assertRedirects(
            self.client.get(reverse('app_catalog_qr', args=['settlement_clerk']), HTTP_HOST='driverform.ru'),
            qr_url,
            fetch_redirect_response=False,
        )

        login = self.client.get(
            clerk_home, HTTP_HOST=urlparse(public_url).netloc, secure=True, follow=True,
        )
        self.assertEqual(urlparse(login.redirect_chain[-1][0]).path, reverse('clerk_login'))
        self.assertContains(login, 'Вход · Делопроизводитель')

    def test_public_catalog_hides_unavailable_release(self):
        self.add_driver_release()
        self.add_excavator_release()
        media = Path(self.media_directory.name) / 'apk'
        (media / 'driver-0.1.10.apk').unlink()
        (media / 'excavator-update.json').write_text('null', encoding='utf-8')
        with self.assertLogs('users.app_catalog', level='ERROR'):
            response = self.client.get(reverse('app_catalog'))
        self.assertNotContains(response, 'class="app-catalog-download"')
        self.assertContains(response, 'data-app-card')

    @override_settings(ALLOWED_HOSTS=['www.driverform.ru'])
    def test_install_links_pick_current_apk_for_role_without_login(self):
        self.add_driver_release()
        self.add_excavator_release()
        for profile, version, title in [('driver', '0.1.10', 'Водитель самосвала'),
                                        ('excavator', '0.1.18', 'Машинист экскаватора')]:
            with self.subTest(profile=profile):
                path = reverse(f'{profile}_apk_install')
                self.assertEqual(path, f'/install/{profile}/')
                opts = dict(HTTP_HOST='www.driverform.ru', secure=True)
                response = self.client.get(path, HTTP_USER_AGENT=ANDROID_USER_AGENT, **opts)
                self.assertContains(response, title)
                self.assertContains(response, f'href="/media/apk/{profile}-{version}.apk"', count=1)
                self.assertContains(response, 'android-install.js')
                self.assertIn('no-store', response['Cache-Control'])
                self.assertNotContains(response, 'data-login-code')
                self.assertNotIn('Location', response)
                for ua in (DESKTOP_USER_AGENT, IPHONE_USER_AGENT):
                    manual = self.client.get(path, HTTP_USER_AGENT=ua, **opts)
                    self.assertNotContains(manual, 'android-install.js')
                self.assertNotContains(manual, '/media/apk/')
                self.add_android_release(profile, version_code=46, version_name='0.2.1')
                current = self.client.get(path, HTTP_USER_AGENT=ANDROID_USER_AGENT, **opts)
                self.assertContains(current, f'href="/media/apk/{profile}-0.2.1.apk"')
                self.assertNotContains(current, f'{profile}-{version}.apk')
                self.assertEqual(self.client.post(path, **opts).status_code, 405)

    def test_install_page_cannot_substitute_a_different_apk(self):
        self.add_driver_release()
        media = Path(self.media_directory.name) / 'apk'
        (media / 'excavator-update.json').write_bytes((media / 'driver-update.json').read_bytes())
        (media / 'driver-0.1.10.apk').unlink()
        with self.assertLogs('users.app_catalog', level='ERROR'):
            for profile in ('driver', 'excavator'):
                page = self.client.get(reverse(f'{profile}_apk_install'), HTTP_USER_AGENT=ANDROID_USER_AGENT)
                self.assertContains(page, 'Повторить попытку', status_code=503)
                self.assertEqual(page['Retry-After'], '60')
                self.assertIn('no-store', page['Cache-Control'])
                self.assertNotIn(b'/media/apk/', page.content)
                self.assertNotIn(b'android-install.js', page.content)
        self.assertEqual(self.client.get('/install/unknown/').status_code, 404)

    @override_settings(ALLOWED_HOSTS=['testserver', 'driverform.ru', 'www.driverform.ru'])
    def test_printed_android_links_follow_each_release_without_caching(self):
        self.add_driver_release()
        self.add_excavator_release()
        for profile, initial in [('driver', '0.1.10'), ('excavator', '0.1.18')]:
            with self.subTest(profile=profile):
                path = f'/apps/android/{profile}/'
                target = f'https://www.driverform.ru/install/{profile}/'
                self.assertEqual(reverse(f'{profile}_apk_download'), path)
                for host in ('driverform.ru', 'www.driverform.ru'):
                    for request in (self.client.get, self.client.head):
                        response = request(path + '?next=https://example.com/', HTTP_HOST=host, secure=True)
                        self.assertRedirects(response, target, fetch_redirect_response=False)
                        self.assertIn('no-store', response['Cache-Control'])
                for version in (initial, '0.2.0'):
                    if version != initial:
                        self.add_android_release(profile, version_code=45, version_name=version)
                    page = self.client.get(path, follow=True, secure=True, HTTP_USER_AGENT=ANDROID_USER_AGENT)
                    self.assertEqual(page.redirect_chain, [(target, 302)])
                    self.assertContains(page, f'href="/media/apk/{profile}-{version}.apk"', count=1)
                    self.assertContains(page, 'android-install.js')
                    self.assertIn('no-store', page['Cache-Control'])
                ios = self.client.get(path, follow=True, secure=True, HTTP_USER_AGENT=IPHONE_USER_AGENT)
                self.assertEqual(ios.redirect_chain, [(target, 302)])
                self.assertNotContains(ios, '/media/apk/')
                self.assertNotContains(ios, 'android-install.js')

    @override_settings(ALLOWED_HOSTS=['testserver', 'www.driverform.ru'])
    def test_printed_android_links_only_allow_published_role_files(self):
        self.add_driver_release()
        self.add_excavator_release()
        media = Path(self.media_directory.name) / 'apk'
        (media / 'driver-0.1.10.apk').unlink()
        (media / 'excavator-update.json').write_bytes((media / 'driver-update.json').read_bytes())
        with self.assertLogs('users.app_catalog', level='ERROR'):
            for profile in ('driver', 'excavator'):
                response = self.client.get(f'/apps/android/{profile}/', follow=True)
                self.assertContains(response, 'Повторить попытку', status_code=503)
                self.assertNotIn(b'/media/apk/', response.content)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn('Location', response)
                self.assertIn('no-store', response['Cache-Control'])
                self.assertEqual(response['Retry-After'], '60')
        self.assertEqual(self.client.get('/apps/android/unknown/').status_code, 404)
        self.assertEqual(self.client.post('/apps/android/driver/').status_code, 405)

    def test_android_sees_configured_apk_buttons_for_its_roles(self):
        self.add_driver_release()
        self.add_excavator_release()
        self.add_access('driver', 'Водитель самосвала')
        self.add_access('excavator_operator', 'Машинист экскаватора')

        response = self.post(user_agent=ANDROID_USER_AGENT)

        self.assertContains(response, '/media/apk/driver-0.1.10.apk')
        self.assertContains(response, '/media/apk/excavator-0.1.18.apk')
        self.assertContains(response, 'data-start-install-option="native"', count=2)
        self.assertNotContains(response, 'data-start-native-open')
        self.assertContains(response, 'data-start-install-option="browser"', count=2)
        self.assertContains(response, '<span>Установить приложение</span> <i>Рекомендуется</i>', count=2)
        self.assertContains(response, '<span>Открыть в браузере</span> <i>ВЕБ-ВЕРСИЯ</i>', count=2)
        self.assertContains(response, '<span>APK · версия 0.1.18</span>', count=1)
        self.assertContains(response, '<span>APK · версия 0.1.10</span>', count=1)
        self.assertContains(response, '<span>Скачать и установить</span>', count=2)
        self.assertNotContains(response, '2. Открыть приложение')
        self.assertNotContains(response, '/native-handoff/')
        self.assertContains(response, '<span>PWA · без установки</span>', count=2)
        self.assertContains(response, 'install=1', count=2)
        self.assertNotContains(response, 'class="start-screen__app-main" href=')
        # Атрибут download заставлял Chrome ругаться «файл может быть опасным».
        self.assertNotContains(response, ' download')
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertContains(response, 'phone=79990000071', count=2)

    def test_excavator_public_filename_follows_the_manifest_version_name(self):
        self.add_excavator_release(version_code=29, version_name='0.2.0')
        self.add_access('excavator_operator', 'Машинист экскаватора')

        response = self.post(user_agent=ANDROID_USER_AGENT)

        self.assertContains(response, '/media/apk/excavator-0.2.0.apk')
        self.assertContains(response, '<span>APK · версия 0.2.0</span>')
        self.assertContains(response, '<span>Скачать и установить</span>')
        self.assertNotContains(response, '/media/apk/excavator-29.apk')

    def test_driver_public_filename_follows_the_manifest_version_name(self):
        self.add_driver_release(version_code=17, version_name='0.2.4')
        self.add_access('driver', 'Водитель самосвала')

        response = self.post(user_agent=ANDROID_USER_AGENT)

        self.assertContains(response, '/media/apk/driver-0.2.4.apk')
        self.assertContains(response, '<span>APK · версия 0.2.4</span>')
        self.assertContains(response, '<span>Скачать и установить</span>')
        self.assertNotContains(response, '/media/apk/driver-17.apk')

    def test_native_phone_handoff_routes_are_removed(self):
        for path in (
            '/.well-known/assetlinks.json',
            '/native-handoff/open/',
            '/native-handoff/redeem/',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_android_does_not_see_button_when_configured_apk_file_is_missing(self):
        self.add_access('driver', 'Водитель самосвала')

        response = self.post(user_agent=ANDROID_USER_AGENT)

        self.assertIsNone(response.context['apps'][0]['apk'])
        self.assertNotContains(response, 'href="/media/apk/driver-0.1.10.apk"')
        self.assertNotContains(response, 'data-start-install-option="native"')
        self.assertNotContains(response, 'data-start-native-open')
        self.assertContains(response, 'data-start-install-option="browser"')

    def test_android_does_not_see_excavator_apk_for_invalid_update_manifest(self):
        self.add_apk('apk/excavator-0.1.18.apk')
        manifest_path = Path(self.media_directory.name) / 'apk/excavator-update.json'
        manifest_path.write_text('{"versionCode": 24}', encoding='utf-8')
        self.add_access('excavator_operator', 'Машинист экскаватора')

        response = self.post(user_agent=ANDROID_USER_AGENT)

        self.assertIsNone(response.context['apps'][0]['apk'])
        self.assertNotContains(response, 'data-start-install-option="native"')

    def test_android_does_not_see_driver_apk_for_invalid_update_manifest(self):
        self.add_apk('apk/driver-0.1.10.apk')
        manifest_path = Path(self.media_directory.name) / 'apk/driver-update.json'
        manifest_path.write_text(
            '{"schemaVersion": 1, "profile": "excavator", "versionCode": 12, "versionName": "0.1.10"}',
            encoding='utf-8',
        )
        self.add_access('driver', 'Водитель самосвала')

        response = self.post(user_agent=ANDROID_USER_AGENT)

        self.assertIsNone(response.context['apps'][0]['apk'])
        self.assertNotContains(response, 'data-start-install-option="native"')

    def test_android_does_not_see_apk_button_for_unsupported_role(self):
        self.add_access('mining_master', 'Горный мастер')

        response = self.post(user_agent=ANDROID_USER_AGENT)

        self.assertTrue(all(item['apk'] is None for item in response.context['apps']))
        self.assertNotContains(response, 'data-start-install-option="native"')
        self.assertContains(response, 'data-start-install-option="browser"')
        self.assertNotContains(response, 'href="/media/apk/')

    def test_iphone_does_not_see_apk_button(self):
        self.add_driver_release()
        self.add_access('driver', 'Водитель самосвала')

        response = self.post(user_agent=IPHONE_USER_AGENT)

        self.assertIsNone(response.context['apps'][0]['apk'])
        self.assertNotContains(response, 'href="/media/apk/driver-0.1.10.apk"')
        self.assertNotContains(response, 'data-start-install-option="native"')
        self.assertNotContains(response, 'data-start-native-open')
        self.assertContains(response, 'data-start-install-option="browser"', count=1)
        self.assertContains(response, '<span>Открыть в браузере</span> <i>ВЕБ-ВЕРСИЯ</i>')
        self.assertContains(response, '<span>PWA · без установки</span>')
        self.assertContains(response, 'install=1', count=1)
        self.assertContains(response, 'После перехода добавьте значок на экран')
        self.assertContains(response, 'start-screen__opt-badge--safari', count=1)
        self.assertNotContains(response, 'start-screen__opt-badge--chrome')
        self.assertContains(response, 'start-screen__opt-note--ios', count=1)

    def test_iphone_shows_only_pwa_action_without_android_block(self):
        self.add_driver_release()
        self.add_access('driver', 'Водитель самосвала')

        response = self.post(user_agent=IPHONE_USER_AGENT)

        self.assertEqual(response.context['apps'][0]['app'].name, 'Водитель самосвала')
        # На iPhone только полноценный браузерный вариант, без блока Android.
        self.assertContains(response, 'data-start-install-option="browser"', count=1)
        self.assertNotContains(response, 'data-start-install-option="native"')
        self.assertContains(response, 'install=1', count=1)
        self.assertNotContains(response, 'href="/media/apk/driver-0.1.10.apk"')
        self.assertNotContains(response, 'data-start-native-open')
        self.assertNotContains(response, 'class="start-screen__app-main" href=')

    @override_settings(
        SUPPORT_CHAT_URL='https://max.ru/u/test',
        SUPPORT_CHAT_LABEL='Написать администратору в MAX',
    )
    def test_administrator_contact_is_offered_before_and_after_the_lookup(self):
        """Застревают не только те, чей номер не нашёлся: человек может
        найтись, но не суметь поставить приложение — ему тоже нужен выход."""
        self.add_access('driver', 'Водитель самосвала')

        form = self.client.get(reverse('universal_start'))
        found = self.post()

        for response in (form, found):
            self.assertContains(response, 'https://max.ru/u/test')
            self.assertContains(response, 'Написать администратору в MAX')
            self.assertContains(response, 'data-support-channel="max"', count=1)
            self.assertContains(response, 'max-support-link-v1.css?v=6')

        unknown = self.client.post(
            reverse('universal_start'),
            {'phone': '+79990000999'},
            follow=True,
        )
        self.assertContains(unknown, 'phone-not-found__chat max-support-link')
        self.assertContains(unknown, 'data-support-channel="max"', count=1)

    @override_settings(SUPPORT_CHAT_URL='')
    def test_administrator_contact_is_hidden_when_no_address_is_configured(self):
        """Ссылка в никуда хуже её отсутствия: человек нажмёт и не поймёт."""
        self.add_access('driver', 'Водитель самосвала')

        response = self.post()

        self.assertNotContains(response, 'data-support-channel="max"')

    def test_start_support_hides_only_for_a_real_visual_keyboard(self):
        response = self.client.get(reverse('universal_start'))
        backend_root = Path(settings.BASE_DIR)
        script = (
            backend_root / 'static' / 'js' / 'start-page-v1.js'
        ).read_text(encoding='utf-8')
        stylesheet = (
            backend_root / 'static' / 'css' / 'start-page-v1.css'
        ).read_text(encoding='utf-8')

        self.assertContains(response, 'start-page-v1.js?v=20260904-8')
        self.assertContains(response, 'start-page-v1.css?v=20260904-16')
        self.assertIn('window.visualViewport || null', script)
        self.assertIn('Math.max(120, baselineHeight * 0.22)', script)
        self.assertIn('window.addEventListener("orientationchange"', script)
        self.assertIn('form.addEventListener("focusin"', script)
        self.assertIn('form.addEventListener("focusout"', script)
        self.assertIn('body.classList.toggle("is-keyboard-open"', script)
        self.assertIn(
            'body.start-page.is-keyboard-open .start-screen__inner > .max-support-link',
            stylesheet,
        )
        self.assertNotIn(
            'body.start-page.is-input-mode .start-screen__inner > .max-support-link',
            stylesheet,
        )

    def test_start_phone_runtime_formats_input_and_guards_double_submit(self):
        script = (
            Path(settings.BASE_DIR) / 'static' / 'js' / 'start-page-v1.js'
        ).read_text(encoding='utf-8')

        self.assertIn('if (digits.charAt(0) === "8")', script)
        self.assertIn('if (digits.charAt(0) === "7")', script)
        self.assertIn('digits.slice(0, 10)', script)
        self.assertIn('form.addEventListener("submit"', script)
        self.assertIn('if (submitting)', script)
        self.assertIn('submitLabel.textContent = "Проверяем…"', script)

    def test_desktop_does_not_see_apk_button(self):
        self.add_excavator_release()
        self.add_access('excavator_operator', 'Машинист экскаватора')

        response = self.post(user_agent=DESKTOP_USER_AGENT)

        self.assertIsNone(response.context['apps'][0]['apk'])
        self.assertNotContains(response, 'href="/media/apk/excavator-0.1.18.apk"')
        self.assertNotContains(response, 'data-start-native-open')
        self.assertContains(response, 'data-start-install-option="browser"')
        self.assertContains(response, 'install=1', count=1)
        self.assertNotContains(response, 'После перехода добавьте значок на экран')


@override_settings(ALLOWED_HOSTS=['driverform.ru', 'www.driverform.ru', '127.0.0.1'])
class AppCatalogClerkCardTests(TestCase):
    """Карточка ведёт на адрес установки вне области действия Driver Form."""

    def test_clerk_card_opens_on_the_install_origin(self):
        catalog = reverse('app_catalog')
        clerk_home = reverse('clerk_home')
        public_url = f'https://www.driverform.ru{clerk_home}'
        qr_url = '/static/img/pwa/qr/settlement_clerk-www.png'

        response = self.client.get(
            catalog,
            HTTP_HOST='driverform.ru',
            secure=True,
        )
        self.assertContains(response, 'data-app-name="Делопроизводитель"')
        self.assertContains(response, 'href="?app=settlement_clerk#connect"')
        self.assertContains(response, f'data-app-url="{public_url}"')
        self.assertContains(response, f'data-app-qr-target="{public_url}"')
        self.assertContains(response, f'data-app-qr="{qr_url}"')

        selected = self.client.get(
            catalog,
            {'app': 'settlement_clerk'},
            HTTP_HOST='127.0.0.1:8000',
        )
        self.assertEqual(
            selected.context['selected_app']['role_code'],
            'settlement_clerk',
        )
        self.assertContains(
            selected,
            f'data-dialog-open href="http://127.0.0.1:8000{clerk_home}"',
        )

        self.assertRedirects(
            self.client.get(
                reverse('app_catalog_qr', args=['settlement_clerk']),
                HTTP_HOST='driverform.ru',
            ),
            qr_url,
            fetch_redirect_response=False,
        )

        login = self.client.get(
            clerk_home,
            HTTP_HOST=urlparse(public_url).netloc,
            secure=True,
        )
        self.assertEqual(login.status_code, 302)
        self.assertEqual(
            urlparse(login['Location']).path,
            reverse('clerk_login'),
        )

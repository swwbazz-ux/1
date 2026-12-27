import json
import re
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from assignments.models import ExcavatorPlacement, HaulAssignment
from core.production_time import production_shift_bounds, production_shift_context
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from shifts.models import EmployeeShift
from users.contractor_board_access import BOARD_SESSION_KEY, board_pin_card, change_board_pin
from users.excavator_machine_access import (
    MAX_LOGIN_FAILURES, change_machine_pins, personnel_only, shift_actor_key, shift_pin_state,
)
from users.models import AdminActionLog, ContractorOrganization, Employee, EmployeeAccess, Role
from users.role_apps import CONTRACTOR_DISPATCHER, get_role_app

from .contractor_dispatcher import board_context
from .dispatcher_excavator_report import dispatcher_excavator_report
from .models import Trip, TripStatus


@override_settings(
    ALLOWED_HOSTS=['testserver'],
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'test-board-pin'}},
)
class ContractorBoardTests(TestCase):
    def setUp(self):
        cache.clear()
        self.url = reverse('dispatcher_control')
        self.alias = reverse('contractor_dispatcher_control')
        self.login_url = reverse('contractor_dispatcher_login')
        self.today = timezone.localdate()
        self.org = ContractorOrganization.objects.create(name='Подрядчик Восток')
        self.other = ContractorOrganization.objects.create(name='Подрядчик Запад')
        self.admin = EmployeeAccess.objects.create(
            employee=Employee.objects.create(full_name='Администратор', status=Employee.Status.ACTIVE),
            role=Role.objects.create(code='admin', name='Администратор'),
            status=EmployeeAccess.Status.ACTIVATED, access_code='821675',
        )
        self.admin_client = Client()
        session = self.admin_client.session
        session['employee_access_id'] = self.admin.pk
        session.save()
        self.pin = self.issue(self.org)
        self.other_pin = self.issue(self.other)
        self.role = Role.objects.get(code=CONTRACTOR_DISPATCHER)
        self.employee = self.person(self.org, '+79990000901')
        self.kind = EquipmentType.objects.get_or_create(name='Экскаватор')[0]
        self.a = self.excavator('Э-501', self.org)
        self.b = self.excavator('Э-802', self.other)
        self.excavator('Э-901', None)
        self.truck = Equipment.objects.create(
            equipment_type=EquipmentType.objects.get_or_create(name='Самосвал')[0],
            garage_number='Чужой-404',
        )
        self.period = production_shift_context()
        self.start, _ = production_shift_bounds(self.period.production_date, self.period.shift_type)
        self.now = self.start + timedelta(hours=5, minutes=30)
        self.shift = self.machine_shift(self.a)
        self.other_shift = self.machine_shift(self.b)
        self.load(self.shift, 36)
        self.load(self.other_shift, 99)
        self.load(self.shift, 55, status=TripStatus.CANCELLED)
        self.downtime(self.shift, 'Ожидание самосвалов')
        self.downtime(self.other_shift, 'Чужой ремонт')
        self.sign_in(self.client, self.pin)

    def issue(self, org):
        request = RequestFactory().get('/')
        change_board_pin(self.admin, org, 'issue', board_pin_card(request, org)['revision'])
        return board_pin_card(request, org)['pin']

    def person(self, org, phone):
        person = Employee.objects.create(
            full_name='Сотрудник ' + phone[-2:], phone=phone, status=Employee.Status.ACTIVE,
            employment_type=Employee.EmploymentType.CONTRACTOR, contractor_organization=org,
            contractor_access_from=self.today - timedelta(days=3),
            contractor_access_until=self.today + timedelta(days=3),
        )
        return person

    def sign_in(self, client, pin):
        response = client.post(self.login_url, {'pin': pin})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)

    def card_url(self, org):
        return reverse('system_admin_reference_detail', args=['contractor-organizations']) + f'?edit={org.pk}'

    def preview_url(self, org):
        return reverse('system_admin_contractor_preview', args=[org.pk])

    def copy_url(self, org):
        return reverse('system_admin_contractor_copy', args=[org.pk])

    def pin_url(self, org):
        return reverse('system_admin_contractor_pin', args=[org.pk])

    def test_list_can_reset_disable_and_reissue_only_selected_board_pin(self):
        url = reverse('system_admin_reference_detail', args=['contractor-organizations'])
        session_key = self.admin_client.session.session_key
        page = self.admin_client.get(url)
        self.assertIn('no-store', page['Cache-Control'])
        row = page.content.decode().split(f'id="reference-record-{self.org.pk}"', 1)[1].split('</article>', 1)[0]
        self.assertIn(f'data-board-pin-url="{self.pin_url(self.org)}"', row)
        self.assertIn('Сбросить PIN', row)
        self.assertIn('Отключить PIN', row)
        revision = re.search(r'data-pin-revision="([^"]+)"', row).group(1)
        reset = {'board_pin_action': 'reset', 'board_pin_revision': revision}
        target = self.pin_url(self.org)
        with patch('users.contractor_board_access.read_contractor_pin') as read_pin:
            response = self.admin_client.post(target, reset)
            read_pin.assert_not_called()
        self.assertContains(response, self.copy_url(self.org))
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(response, 'data-machine-pin-value')
        new_pin = self.admin_client.post(self.copy_url(self.org)).json()['pin']
        self.assertNotEqual(new_pin, self.pin)
        self.assertEqual(self.client.get(self.url, headers={'X-Contractor-Board': 'refresh'}).status_code, 403)
        self.assertEqual(Client().post(self.login_url, {'pin': self.pin}).status_code, 400)
        self.sign_in(self.client, new_pin)
        stale = self.admin_client.post(target, reset)
        self.assertContains(stale, 'Доступ уже изменён', status_code=409)
        self.assertEqual(stale.context['pin_state'], response.context['pin_state'])
        self.assertEqual(self.admin_client.post(self.copy_url(self.org)).json()['pin'], new_pin)
        disabled = self.admin_client.post(target, {
            'board_pin_action': 'disable', 'board_pin_revision': stale.context['pin_state']['revision'],
        })
        self.assertContains(disabled, 'Выдать PIN')
        self.assertNotContains(disabled, 'data-board-copy-url')
        self.assertNotContains(disabled, 'Сбросить PIN')
        self.assertEqual(self.client.get(self.url, headers={'X-Contractor-Board': 'refresh'}).status_code, 403)
        self.assertEqual(self.admin_client.post(self.copy_url(self.org)).status_code, 409)
        issued = self.admin_client.post(target, {
            'board_pin_action': 'issue', 'board_pin_revision': disabled.context['pin_state']['revision'],
        })
        self.assertContains(issued, 'Скопировать ссылку и PIN')
        self.sign_in(Client(), self.admin_client.post(self.copy_url(self.org)).json()['pin'])
        self.assertEqual(self.admin_client.post(self.copy_url(self.other)).json()['pin'], self.other_pin)
        self.assertEqual(self.admin_client.session.session_key, session_key)
        audit = AdminActionLog.objects.filter(actor=self.admin.employee, object_type='ContractorOrganization',
                                              object_id=self.org.pk)
        self.assertEqual(audit.filter(action='Сброшен PIN пульта подрядчика').count(), 1)
        self.assertEqual(audit.filter(action='Отключён PIN пульта подрядчика').count(), 1)

    def test_list_pin_change_requires_active_admin_csrf_and_matching_revision(self):
        url = self.pin_url(self.org)
        revision = board_pin_card(RequestFactory().get('/'), self.org)['revision']
        data = {'board_pin_action': 'reset', 'board_pin_revision': revision}
        self.assertEqual(self.admin_client.get(url).status_code, 405)
        protected = Client(enforce_csrf_checks=True)
        protected.cookies = self.admin_client.cookies
        for client in (Client(), self.client, protected):
            self.assertEqual(client.post(url, data).status_code, 403)
        self.assertEqual(self.admin_client.post(url, {**data, 'board_pin_action': 'delete'}).status_code, 400)
        self.assertEqual(self.admin_client.post(url, {'board_pin_action': 'disable'}).status_code, 409)
        self.assertEqual(self.admin_client.post(self.pin_url(self.other), data).status_code, 409)
        self.assertEqual(self.admin_client.post(self.copy_url(self.other)).json()['pin'], self.other_pin)
        self.admin.is_active = False
        self.admin.save()
        self.assertEqual(self.admin_client.post(url, data).status_code, 409)
        self.assertEqual(board_pin_card(RequestFactory().get('/'), self.org)['pin'], self.pin)

    def test_list_refreshes_pin_editor_only_for_same_organization(self):
        url = self.pin_url(self.org)
        revision = board_pin_card(RequestFactory().get('/'), self.org)['revision']
        data = {'board_pin_action': 'reset', 'board_pin_revision': revision, 'edit': self.other.pk}
        response = self.admin_client.post(url, data)
        self.assertNotContains(response, 'id="contractor-board-pin"')
        data.update(edit=self.org.pk, board_pin_revision=response.context['pin_state']['revision'])
        refreshed = self.admin_client.post(url, data)
        self.assertContains(refreshed, 'id="contractor-board-pin"')
        self.assertEqual(refreshed.context['board_pin']['pin'], self.admin_client.post(self.copy_url(self.org)).json()['pin'])
        self.assertEqual(refreshed.context['board_pin']['revision'], refreshed.context['pin_state']['revision'])

    def test_list_offers_copy_only_for_enabled_boards_without_reading_pins(self):
        url = reverse('system_admin_reference_detail', args=['contractor-organizations'])
        new = ContractorOrganization.objects.create(name='Без PIN')
        self.manage_pin(self.other, 'disable')
        with patch('users.contractor_board_access.read_contractor_pin') as read_pin:
            page = self.admin_client.get(url)
            read_pin.assert_not_called()
        self.assertContains(page, f'data-board-copy-url="{self.copy_url(self.org)}"', count=1)
        self.assertNotContains(page, self.copy_url(self.other))
        self.assertNotContains(page, self.copy_url(new))
        self.assertContains(page, self.preview_url(new))
        self.assertEqual(self.admin_client.post(self.copy_url(new)).status_code, 409)
        self.role.is_active = False
        self.role.save()
        self.assertNotContains(self.admin_client.get(url), self.copy_url(self.org))
        self.assertEqual(self.admin_client.post(self.copy_url(self.org)).status_code, 409)

    def test_copy_returns_current_pin_for_one_organization_and_keeps_sessions(self):
        session_key = self.admin_client.session.session_key
        for org, pin in ((self.org, self.pin), (self.other, self.other_pin)):
            card = self.admin_client.get(self.card_url(org)).context['board_pin']
            response = self.admin_client.post(self.copy_url(org))
            self.assertEqual(response.json(), {'login_url': card['login_url'], 'pin': pin})
            self.assertIn('no-store', response['Cache-Control'])
            self.assertEqual(board_pin_card(RequestFactory().get('/'), org)['revision'], card['revision'])
        self.assertEqual(self.admin_client.session.session_key, session_key)
        self.assertContains(self.client.get(self.url), 'Э-501')
        url = self.copy_url(self.org)
        new_pin = self.manage_pin(self.org, 'reset').context['board_pin']['pin']
        self.assertNotEqual(new_pin, self.pin)
        self.assertEqual(self.admin_client.post(url).json()['pin'], new_pin)
        self.manage_pin(self.org, 'disable')
        denied = self.admin_client.post(url)
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(denied.content, b'')
        self.assertIn('no-store', denied['Cache-Control'])

    def test_copy_requires_active_admin_csrf_and_current_contract(self):
        url = self.copy_url(self.org)
        self.assertEqual(self.admin_client.get(url).status_code, 405)
        for client in (Client(), self.client):
            self.assertEqual(client.post(url).status_code, 403)
        protected = Client(enforce_csrf_checks=True)
        protected.cookies = self.admin_client.cookies
        self.assertEqual(protected.post(url).status_code, 403)
        self.org.contract_valid_until = self.today - timedelta(days=1)
        self.org.save()
        self.assertEqual(self.admin_client.post(url).status_code, 409)
        self.assertNotContains(self.admin_client.get(self.card_url(self.org)), url)
        self.admin.is_active = False
        self.admin.save()
        # Неактивную сессию для POST блокирует middleware до вызова обработчика.
        denied = self.admin_client.post(self.copy_url(self.other))
        self.assertNotContains(denied, self.other_pin, status_code=409)

    def test_preview_links_in_organization_list_without_edit_or_pin_lookup(self):
        url = reverse('system_admin_reference_detail', args=['contractor-organizations'])
        blocked = ContractorOrganization.objects.create(name='Без допуска', is_active=False)
        with patch('users.contractor_board_access.board_pin_card') as pin_card:
            page = self.admin_client.get(url)
            pin_card.assert_not_called()
        self.assertNotContains(page, 'id="contractor-board-pin"')
        self.assertContains(page, 'Посмотреть глазами подрядчика', count=2)
        self.assertNotContains(page, self.preview_url(blocked))
        html = page.content.decode()
        for org in (self.org, self.other):
            row = html.split(f'id="reference-record-{org.pk}"', 1)[1].split('</article>', 1)[0]
            self.assertIn(f'href="{self.preview_url(org)}"', row)
            self.assertIn('target="_blank" rel="noopener noreferrer"', row)
            self.assertIn(f'href="{self.card_url(org)}"', row)
        filtered = self.admin_client.get(url, {'q': 'Запад'})
        self.assertContains(filtered, self.preview_url(self.other))
        self.assertNotContains(filtered, self.preview_url(self.org))

    def test_admin_preview_matches_pin_board_and_keeps_two_tabs_separate(self):
        session_key = self.admin_client.session.session_key
        url = self.preview_url(self.org)
        card = self.admin_client.get(self.card_url(self.org))
        self.assertContains(card, 'Посмотреть глазами подрядчика')
        self.assertContains(card, f'href="{url}"')
        reserve = self.excavator('Э-517', self.org)
        other_reserve = self.excavator('Э-817', self.other)
        with patch('trips.contractor_dispatcher.timezone.now', return_value=self.now):
            ordinary = self.client.get(self.url)
            preview = self.admin_client.get(url, {'organization': self.other.pk})
            self.assertTemplateUsed(preview, 'trips/dispatcher_control.html')
            self.assertContains(preview, f'data-url="{url}"')
            self.assertContains(preview, 'data-close-contractor-preview')
            self.assertContains(ordinary, 'href="/logout/"')
            self.assertNotContains(ordinary, 'data-close-contractor-preview')
            self.assertContains(preview, 'data-gd-excavator-shift')
            for marker in ('href="/logout/"', 'data-login=', 'data-worker=', 'rel="manifest"',
                           'data-dispatcher-move-url', 'data-gd-face-toggle', 'Э-802'):
                self.assertNotContains(preview, marker)
            other = self.admin_client.get(self.preview_url(self.other))
            self.assertContains(other, 'Э-802')
            self.assertNotContains(other, 'Э-501')
            self.assertNotEqual(other.context['revision'], preview.context['revision'])
            refreshed = self.admin_client.get(url, headers={'X-Contractor-Board': 'refresh'})
            self.assertTemplateUsed(refreshed, 'trips/includes/dispatcher_board.html')
            self.assertTemplateNotUsed(refreshed, 'trips/dispatcher_control.html')
            for response in (preview, refreshed):
                self.assertEqual(response['X-Contractor-Board'], 'v1')
                self.assertIn('no-store', response['Cache-Control'])
                self.assertIn('*', response['Vary'])
                self.assertEqual(response.context['revision'], preview.context['revision'])
                for key in ('totals', 'cards', 'dispatcher_dashboard'):
                    self.assertEqual(response.context[key], ordinary.context[key])
                garage = response.context['dispatcher_dashboard']['excavator_garage_tiles']
                self.assertEqual([tile['card_id'] for tile in garage], [str(reserve.pk)])
                self.assertNotIn(str(other_reserve.pk), response.context['dispatcher_dashboard']['equipment_cards'])
        self.assertEqual(self.admin_client.session.session_key, session_key)
        self.assertEqual(self.admin_client.session['employee_access_id'], self.admin.pk)
        self.assertNotIn(BOARD_SESSION_KEY, self.admin_client.session)
        card = self.admin_client.get(self.card_url(self.org))
        self.assertEqual(card.context['board_pin']['pin'], self.pin)
        self.assertContains(self.client.get(self.url), 'Э-501')

    def test_preview_before_issue_or_after_disable_does_not_grant_access(self):
        org = ContractorOrganization.objects.create(name='Без доступа')
        machine = self.excavator('Э-603', org)
        self.manage_pin(self.org, 'disable')
        before = EmployeeAccess.objects.count()
        for owner, equipment in ((org, machine), (self.org, self.a)):
            self.assertContains(self.admin_client.get(self.card_url(owner)), self.preview_url(owner))
            preview = self.admin_client.get(self.preview_url(owner))
            self.assertEqual([card['id'] for card in preview.context['cards']], [equipment.pk])
            self.assertFalse(board_pin_card(RequestFactory().get('/'), owner)['enabled'])
        self.assertEqual(EmployeeAccess.objects.count(), before)
        self.assertEqual(Client().post(self.login_url, {'pin': self.pin}).status_code, 400)

    def test_preview_and_refresh_require_active_admin_and_valid_contract(self):
        url = self.preview_url(self.org)
        self.assertEqual(self.admin_client.post(url).status_code, 405)
        for headers in ({}, {'X-Contractor-Board': 'refresh'}):
            for client in (Client(), self.client):
                self.assertEqual(client.get(url, headers=headers).status_code, 403)
        self.assertEqual(self.admin_client.get(url).status_code, 200)
        self.org.contract_valid_until = self.today - timedelta(days=1)
        self.org.save()
        page = self.admin_client.get(self.card_url(self.org))
        self.assertNotContains(page, url)
        self.assertContains(page, self.preview_url(self.other))
        for headers in ({}, {'X-Contractor-Board': 'refresh'}):
            self.assertEqual(self.admin_client.get(url, headers=headers).status_code, 403)
        other_url = self.preview_url(self.other)
        self.assertEqual(self.admin_client.get(other_url).status_code, 200)
        self.admin.is_active = False
        self.admin.save()
        for headers in ({}, {'X-Contractor-Board': 'refresh'}):
            self.assertEqual(self.admin_client.get(other_url, headers=headers).status_code, 403)

    def manage_pin(self, org, action):
        url = self.card_url(org)
        card = self.admin_client.get(url)
        self.assertIn('no-store', card['Cache-Control'])
        response = self.admin_client.post(url, {
            'board_pin_action': action, 'board_pin_revision': card.context['board_pin']['revision'],
        })
        self.assertRedirects(response, url + '#contractor-board-pin', fetch_redirect_response=False)
        self.assertIn('no-store', response['Cache-Control'])
        return self.admin_client.get(url)

    def test_issue_through_organization_without_personal_access_or_phone(self):
        org = ContractorOrganization.objects.create(name='Новый подрядчик')
        before = personnel_only(Employee.objects.all()).count()
        with patch('users.excavator_machine_access.secrets.randbelow', side_effect=[int(self.pin), 42, 43, 44]):
            card = self.manage_pin(org, 'issue')
        self.assertEqual(personnel_only(Employee.objects.all()).count(), before)
        pin = card.context['board_pin']['pin']
        self.assertRegex(pin, r'^00004[234]$')
        self.assertNotEqual(pin, self.pin)
        self.assertContains(card, 'Скопировать ссылку и PIN')
        self.assertContains(card, self.login_url)
        self.assertContains(card, pin)
        self.assertNotContains(card, 'name="machine_pin_action"')
        self.assertNotContains(self.admin_client.get(reverse('system_admin_employee_create')), self.role.name)
        self.assertFalse(EmployeeAccess.objects.filter(access_code=pin).exists())
        audit = AdminActionLog.objects.filter(object_type='ContractorOrganization', object_id=org.pk)
        self.assertTrue(audit.filter(actor=self.admin.employee, action='Выдан PIN пульта подрядчика').exists())
        self.assertNotIn(pin, str(list(audit.values('action', 'old_value', 'new_value', 'comment'))))
        client = Client()
        self.sign_in(client, pin)
        self.assertNotIn('employee_access_id', client.session)
        self.assertContains(client.get(self.url), 'Нет закреплённых экскаваторов')
        self.assertEqual(client.get(self.card_url(org)).status_code, 403)

    def test_parallel_devices_reset_disable_and_new_issue(self):
        phone = Client()
        foreign = Client()
        self.sign_in(phone, self.pin)
        self.sign_in(foreign, self.other_pin)
        headers = {'X-Contractor-Board': 'refresh'}
        for device in (self.client, phone):
            page = device.get(self.url, {'organization': self.other.pk}, headers=headers)
            self.assertContains(page, 'Э-501')
            self.assertNotContains(page, 'Э-802')
        new_pin = self.manage_pin(self.org, 'reset').context['board_pin']['pin']
        self.assertNotEqual(new_pin, self.pin)
        for device in (self.client, phone):
            self.assertEqual(device.get(self.url, headers=headers).status_code, 403)
            self.assertRedirects(device.get(self.alias), self.login_url, fetch_redirect_response=False)
        self.assertEqual(Client().post(self.login_url, {'pin': self.pin}).status_code, 400)
        self.sign_in(phone, new_pin)
        self.assertContains(phone.get(self.url), 'Э-501')
        card = self.manage_pin(self.org, 'disable')
        self.assertFalse(card.context['board_pin']['enabled'])
        self.assertNotContains(card, new_pin)
        self.assertEqual(phone.get(self.url, headers=headers).status_code, 403)
        self.assertEqual(Client().post(self.login_url, {'pin': new_pin}).status_code, 400)
        self.manage_pin(self.org, 'issue')
        self.assertEqual(phone.get(self.url, headers=headers).status_code, 403)
        self.assertContains(foreign.get(self.url, headers=headers), 'Э-802')

    def test_old_card_or_wrong_organization_cannot_reset_pin(self):
        url = self.card_url(self.org)
        revision = self.admin_client.get(url).context['board_pin']['revision']
        payload = {'board_pin_action': 'reset', 'board_pin_revision': revision}
        self.assertContains(self.admin_client.post(self.card_url(self.other), payload), 'Доступ уже изменён')
        self.assertEqual(self.client.post(url, payload).status_code, 403)
        self.assertEqual(Client().post(url, payload).status_code, 404)
        self.assertEqual(self.admin_client.post(url, payload).status_code, 302)
        self.assertContains(self.admin_client.post(url, payload), 'Доступ уже изменён')
        self.sign_in(Client(), self.other_pin)

    def test_expired_organization_cannot_issue_or_show_pin_but_can_revoke(self):
        self.org.is_active = False
        self.org.save()
        card = self.admin_client.get(self.card_url(self.org))
        self.assertIsNone(card.context['board_pin']['pin'])
        html = card.content.decode()
        row = html.split(f'id="reference-record-{self.org.pk}"', 1)[1].split('</article>', 1)[0]
        editor = html.split('id="contractor-board-pin"', 1)[1].split('</details>', 1)[0]
        for area in (row, editor):
            self.assertIn('Отключить PIN', area)
            self.assertNotIn('Сбросить PIN', area)
        payload = {'board_pin_action': 'reset', 'board_pin_revision': card.context['board_pin']['revision']}
        self.assertEqual(self.admin_client.post(self.pin_url(self.org), payload).status_code, 409)
        card = self.manage_pin(self.org, 'disable')
        self.assertNotContains(card, 'Выдать PIN из 6 цифр')
        response = self.admin_client.post(self.card_url(self.org), {
            'board_pin_action': 'issue', 'board_pin_revision': card.context['board_pin']['revision'],
        })
        self.assertContains(response, 'Проверьте допуск организации')
        self.org.is_active = True
        self.org.save()
        self.assertEqual(Client().post(self.login_url, {'pin': self.pin}).status_code, 400)

    def test_no_personal_login_after_pin_revocation(self):
        self.manage_pin(self.org, 'disable')
        access = EmployeeAccess.objects.create(
            employee=self.employee, role=self.role, status=EmployeeAccess.Status.ACTIVATED, access_code='571239',
        )
        client = Client()
        client.post(reverse('login'), {'phone': self.employee.phone, 'access_code': access.access_code, 'action': 'login'})
        self.assertNotIn('employee_access_id', client.session)
        session = client.session
        session['employee_access_id'] = access.id
        session.save()
        self.assertEqual(client.get(self.url).status_code, 403)
        self.assertEqual(client.get(self.alias).status_code, 403)
        self.assertEqual(client.get(self.url, headers={'X-Contractor-Board': 'refresh'}).status_code, 403)

    def test_board_and_machine_pins_cannot_be_interchanged(self):
        Role.objects.get_or_create(code='excavator_operator', defaults={'name': 'Машинист'})
        machine_pin = change_machine_pins(self.a, action='issue', shift_types=('day',))['day']
        self.assertNotEqual(machine_pin, self.pin)
        self.assertEqual(Client().post(reverse('machine_excavator_login'), {'pin': self.pin}).status_code, 400)
        self.assertEqual(Client().post(self.login_url, {'pin': machine_pin}).status_code, 400)
        self.manage_pin(self.org, 'disable')
        self.assertEqual(shift_pin_state(self.a, 'day'), (True, machine_pin))

    def test_logout_is_local_and_invalid_pin_is_limited(self):
        phone = Client()
        self.sign_in(phone, self.pin)
        self.assertRedirects(phone.get('/logout/'), self.login_url)
        self.assertContains(self.client.get(self.url), 'Э-501')
        for _ in range(MAX_LOGIN_FAILURES):
            self.assertEqual(phone.post(self.login_url, {'pin': 'wrong'}).status_code, 400)
        self.assertEqual(phone.post(self.login_url, {'pin': self.pin}).status_code, 429)
        entries = AdminActionLog.objects.filter(object_type=CONTRACTOR_DISPATCHER)
        self.assertTrue(entries.filter(action_code='auth_success').exists())
        self.assertTrue(entries.filter(action_code='auth_denied', action='Временное ограничение после повторных попыток').exists())
        self.assertFalse(AdminActionLog.objects.filter(object_type='machine').exists())
        self.assertNotIn(self.pin, str(list(entries.values('action', 'old_value', 'new_value', 'comment'))))

    def excavator(self, number, org):
        return Equipment.objects.create(
            garage_number=number, equipment_type=self.kind, is_own=not org, contractor_organization=org,
        )

    def machine_shift(self, unit):
        actor = Employee.objects.create(
            full_name='Машинист ' + unit.garage_number,
            personnel_number=shift_actor_key(unit, self.period.shift_type), status=Employee.Status.ACTIVE,
        )
        return EmployeeShift.objects.create(
            employee=actor, equipment=unit, shift_type=self.period.shift_type,
            workplace_code='excavator_operator', opened_at=self.start, start_fuel=450,
            plan_status='assigned', plan_calculation_mode='volume_m3', plan_value=360,
        )

    def load(self, shift, amount, status=TripStatus.COMPLETED):
        return Trip.objects.create(
            excavator=shift.equipment, truck=self.truck, loading_shift=shift, excavator_operator=shift.employee,
            loaded_at=self.start + timedelta(hours=1), volume_m3=amount, tonnage=amount * 2,
            rock_type=RockType.objects.get_or_create(name='Порода ' + shift.equipment.garage_number)[0],
            dump_point=DumpPoint.objects.get_or_create(name='Внутренняя точка')[0], status=status,
            note='Скрытый комментарий',
        )

    def downtime(self, shift, name):
        return DowntimeEvent.objects.create(
            equipment=shift.equipment, employee=shift.employee,
            reason=DowntimeReason.objects.get_or_create(name=name)[0],
            started_at=self.now - timedelta(minutes=27), comment='Скрытая причина',
        )

    def test_isolation_for_html_refresh_totals_and_details(self):
        HaulAssignment.objects.create(excavator=self.a, truck=self.truck, status='accepted')
        ExcavatorPlacement.objects.create(excavator=self.a, loading_horizon='85', loading_block='4')
        with patch('trips.contractor_dispatcher.timezone.now', return_value=self.now):
            for headers in ({}, {'X-Contractor-Board': 'refresh'}):
                response = self.client.get(self.url, {'organization': self.other.pk, 'excavator': self.b.pk}, headers=headers)
                self.assertContains(response, 'Э-501')
                self.assertContains(response, 'Ожидание самосвалов')
                self.assertContains(response, '27 мин')
                self.assertContains(response, 'Гор. 85')
                self.assertContains(response, '10%')
                self.assertContains(response, 'Назначено 1')
                self.assertEqual(response.context['totals'], {'count': 1, 'volume': '36', 'tons': '72'})
                hours = response.context['cards'][0]['hours']
                self.assertEqual([hour['count'] for hour in hours], [0, 1, 0, 0, 0, 0])
                self.assertIn('no-store', response['Cache-Control'])
                self.assertIn('*', response['Vary'])
                for value in ('Э-802', 'Э-901', 'Чужой', 'Запад', 'Внутренняя точка', 'Скрыт',
                              'Машинист Э-', 'dispatcher/control/card/', 'data-dispatcher-drag', self.employee.phone):
                    self.assertNotContains(response, value)
        self.assertFalse(DowntimeEvent.objects.filter(ended_at__isnull=False).exists())
        self.assertEqual(Trip.objects.count(), 3)

    def embedded_cards(self, page):
        payload = page.content.decode().split('id="gd-equipment-cards-data"', 1)[1]
        return json.loads(payload.split('>', 1)[1].split('</script>', 1)[0])

    def test_excavator_report_matches_dispatcher_for_owned_trucks_and_preview(self):
        from .views import format_dispatcher_plan_number

        self.truck.is_own = False
        self.truck.contractor_organization = self.org
        self.truck.garage_number = 'С-183'
        self.truck.save()
        second = self.load(self.shift, 24)
        second.actual_dump_point = DumpPoint.objects.create(name='Отвал 8')
        second.completed_at = second.loaded_at + timedelta(minutes=14)
        second.save()
        _, end = production_shift_bounds(self.period.production_date, self.period.shift_type)
        with patch('trips.contractor_dispatcher.timezone.now', return_value=self.now):
            context = board_context(self.org, self.now)
            expected = dispatcher_excavator_report(
                self.a, Trip.objects.exclude(status=TripStatus.CANCELLED),
                plan=context['cards'][0]['plan'], start=self.start, end=end, now=self.now,
                open_shifts={}, format_number=format_dispatcher_plan_number,
            )
            for client, url in ((self.client, self.url), (self.admin_client, self.preview_url(self.org))):
                for headers in ({}, {'X-Contractor-Board': 'refresh'}):
                    page = client.get(url, headers=headers)
                    cards = self.embedded_cards(page)
                    report = cards[f'complex-equipment-{self.a.pk}']['shift_report']
                    self.assertEqual(report, {'excavator_shift': expected})
                    self.assertContains(page, 'С-183')
                    self.assertIn('Отвал 8', str(report))
                    self.assertNotIn('Чужой ремонт', str(cards))
                    self.assertNotIn('Скрытый комментарий', str(cards))
        self.assertEqual(expected['trucks'][0]['counts'], [1, 1])
        self.assertEqual(expected['volume'], '60')

    def own_truck_shift(self):
        self.truck.is_own = False
        self.truck.contractor_organization = self.org
        self.truck.garage_number = '117'
        self.truck.save()
        return EmployeeShift.objects.create(
            employee=self.employee, equipment=self.truck, shift_type=self.period.shift_type,
            workplace_code='driver', opened_at=self.start, plan_status='assigned',
            plan_calculation_mode='trips', plan_value=4,
        )

    def test_truck_report_matches_dispatcher_for_pin_preview_and_refresh(self):
        from .views import get_operational_state_version

        shift = self.own_truck_shift()
        HaulAssignment.objects.create(excavator=self.a, truck=self.truck, status='accepted')
        done = self.load(self.shift, 24)
        done.driver, done.unloading_shift = self.employee, shift
        done.assigned_dump_point = done.dump_point
        done.actual_dump_point = DumpPoint.objects.create(name='Склад 12')
        done.completed_at = done.loaded_at + timedelta(minutes=14)
        done.save()
        moving = self.load(self.shift, 30, status=TripStatus.LOADED_WAITING_UNLOAD)
        moving.driver_control_shift = shift
        moving.driver_participation_recorded = True
        moving.loaded_at = self.now - timedelta(minutes=2)
        moving.save()
        self.downtime(shift, 'Ожидание разгрузки')
        key = str(self.truck.pk)
        with patch('trips.contractor_dispatcher.timezone.now', return_value=self.now):
            response = self.admin_client.get(
                reverse('dispatcher_equipment_detail', args=['equipment', self.truck.pk]),
                {'state_version': get_operational_state_version()},
                HTTP_ACCEPT='application/json', HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(response.status_code, 200)
            internal = response.json()['card']
            # Внутренние идентификаторы для карандаша остаются только у диспетчера.
            rows = internal['shift_report']['truck_shift']['trips']
            self.assertEqual({row.pop('trip_id') for row in rows}, {moving.pk, done.pk})
            for client, url in ((self.client, self.url), (self.admin_client, self.preview_url(self.org))):
                for headers in ({}, {'X-Contractor-Board': 'refresh'}):
                    page = client.get(url, headers=headers)
                    card = self.embedded_cards(page)[key]
                    self.assertEqual(card['shift_report'], internal['shift_report'])
                    self.assertEqual(card['plan']['progress_percent'], 25)
                    self.assertEqual(card['downtime']['reason'], 'Ожидание разгрузки')
                    self.assertNotIn('event_id', card['downtime'])
                    for field in ('employee', 'manual_trip', 'trip_history_url', 'shift', 'settings'):
                        self.assertNotIn(field, card)
                    self.assertNotContains(page, self.employee.phone)
                    self.assertNotIn('Скрытый комментарий', str(card))
        report = internal['shift_report']['truck_shift']
        self.assertEqual((report['completed'], report['in_transit'], report['volume']), (1, 1, '54'))
        self.assertEqual(report['origins'][0]['counts'], [1, 1])
        self.assertEqual(report['origins'][0]['average'], '14 мин')
        self.assertEqual(report['destinations'], [{'label': 'Склад 12', 'count': 1}])
        self.assertEqual(report['trips'][1]['assigned'], done.dump_point.name)
        self.assertEqual(report['downtimes']['total'], '27 мин')

    def test_truck_garage_hides_foreign_complex_and_excludes_unrelated_shifts(self):
        shift = self.own_truck_shift()
        outsider = self.person(self.other, '+79990000906')
        for amount, driver, status in (
            (24, self.employee, TripStatus.COMPLETED), (60, outsider, TripStatus.COMPLETED),
            (15, self.employee, TripStatus.CANCELLED),
        ):
            trip = self.load(self.other_shift, amount, status=status)
            trip.rock_type = RockType.objects.get_or_create(name='Вскрыша')[0]
            trip.unloading_shift, trip.driver = shift, driver
            trip.completed_at = trip.loaded_at + timedelta(minutes=15)
            trip.save()
        self.downtime(shift, 'Ожидание погрузки')
        shift.closed_at = self.now - timedelta(minutes=7)
        shift.save()
        cards = board_context(self.org, self.now)['dispatcher_dashboard']['equipment_cards']
        key = str(self.truck.pk)
        report = cards[key]['shift_report']['truck_shift']
        self.assertEqual(report['volume'], '24')
        self.assertEqual(report['origins'][0]['excavator'], 'Сторонний 1')
        self.assertEqual(report['trips'][0]['excavator'], 'Сторонний 1')
        self.assertNotIn('802', str(report['origins']))
        self.assertNotIn('excavator_id', report['trips'][0])
        self.assertEqual(report['downtimes']['total'], '20 мин')
        self.assertFalse(cards[key]['downtime'])
        self.truck.contractor_organization = self.other
        self.truck.save()
        self.assertNotIn(key, board_context(self.org, self.now)['dispatcher_dashboard']['equipment_cards'])
        new_card = board_context(self.other, self.now)['dispatcher_dashboard']['equipment_cards'][key]
        self.assertFalse(new_card['shift_report']['truck_shift']['has_driver_shift'])
        self.assertEqual(new_card['shift_report']['truck_shift']['volume'], '99')  # Только собственная погрузка.
        self.assertNotIn('Ожидание погрузки', str(new_card))
        self.assertIsNone(new_card['plan']['progress_percent'])

    def test_truck_transfer_does_not_move_previous_drivers_work_to_new_pin(self):
        shift = self.own_truck_shift()
        trip = self.load(self.shift, 24)
        trip.driver, trip.unloading_shift = self.employee, shift
        trip.actual_dump_point = DumpPoint.objects.create(name='Старый маршрут')
        trip.completed_at = trip.loaded_at + timedelta(minutes=11)
        trip.save()
        self.downtime(shift, 'Старый простой')
        second = Client()
        self.sign_in(second, self.other_pin)
        key = str(self.truck.pk)
        with patch('trips.contractor_dispatcher.timezone.now', return_value=self.now):
            page = self.client.get(self.url)
            old_card = self.embedded_cards(page)[key]
            self.assertIn('Старый маршрут', str(old_card))
            self.assertIn('Старый простой', str(old_card))
            self.truck.contractor_organization = self.other
            self.truck.save()
            headers = {'X-Contractor-Board': 'refresh'}
            previous = self.client.get(self.url, headers=headers)
            self.assertNotIn(key, self.embedded_cards(previous))
            for client, url in ((second, self.url), (self.admin_client, self.preview_url(self.other))):
                page = client.get(url, headers=headers)
                cards = self.embedded_cards(page)
                self.assertIn(key, cards)
                self.assertNotIn('Старый маршрут', str(cards))
                self.assertNotIn('Старый простой', str(cards))
                self.assertNotContains(page, self.employee.phone)

    def test_only_master_and_deputy_need_the_compact_truck_dialog(self):
        from django.template.loader import render_to_string

        for flags, compact in (
            ({}, False), ({'contractor_dispatcher_viewer': True}, False), ({'mining_master_tablet': True}, True),
            ({'deputy_dispatcher_viewer': True}, True), ({'mining_master_mobile_enabled': True}, True),
        ):
            html = render_to_string('trips/includes/dispatcher_equipment_detail.html', flags)
            self.assertEqual('data-gd-truck-shift-dialog' in html, compact)
            if not compact:
                self.assertIn('data-gd-excavator-shift', html)

    def test_parked_truck_without_driver_shows_only_own_excavator_loads(self):
        self.truck.is_own = False
        self.truck.contractor_organization = self.org
        self.truck.save()
        card = board_context(self.org, self.now)['dispatcher_dashboard']['equipment_cards'][str(self.truck.pk)]
        report = card['shift_report']['truck_shift']
        self.assertFalse(report['has_driver_shift'])
        self.assertEqual(report['volume'], '36')
        self.assertEqual([row['excavator'] for row in report['trips']], ['K-501'])
        self.assertNotIn('Чужой ремонт', str(card))

    def test_excavator_report_groups_outside_trucks_without_revealing_their_identity(self):
        second = self.load(self.shift, 12)
        second.truck = Equipment.objects.create(
            equipment_type=self.truck.equipment_type, garage_number='С-859', is_own=False,
            contractor_organization=self.other,
        )
        second.assigned_dump_point = DumpPoint.objects.create(name='Внутреннее направление')
        second.save()
        self.load(self.shift, 15)
        report = board_context(self.org, self.now)['cards'][0]['excavator_shift']
        self.assertEqual(len(report['trips']), 3)
        self.assertCountEqual([row['total'] for row in report['trucks']], [1, 2])
        self.assertCountEqual([row['count'] for row in report['destinations']], [1, 2])
        for truck in report['trucks']:
            self.assertTrue(truck['id'].startswith('external-'))
            rows = [t for t in report['trips'] if t['truck_id'] == truck['id']]
            self.assertEqual(len(rows), truck['total'])
            self.assertEqual({r['truck_label'] for r in rows}, {truck['truck_label']})
        for hidden in ('С-859', 'Чужой', 'Внутренн', 'Запад', 'Скрыт'):
            self.assertNotIn(hidden, str(report))

    def test_external_point_alias_cannot_merge_with_a_real_destination(self):
        owned = Equipment.objects.create(
            equipment_type=self.truck.equipment_type, garage_number='С-153', is_own=False,
            contractor_organization=self.org,
        )
        trip = self.load(self.shift, 18)
        trip.truck = owned
        trip.actual_dump_point = DumpPoint.objects.create(name='Точка 1')
        trip.assigned_dump_point = DumpPoint.objects.create(name='Склад 5')
        trip.save()
        report = board_context(self.org, self.now)['cards'][0]['excavator_shift']
        self.assertEqual({d['label'] for d in report['destinations']}, {'Точка 1', 'Точка 2'})
        self.assertEqual({row['destination'] for row in report['trips']}, {'Точка 1', 'Точка 2'})
        self.assertIn('Склад 5', str(report))
        self.assertNotIn('Внутренняя точка', str(report))

    def test_reuses_dispatcher_screen_without_commands_or_personnel(self):
        response = self.client.get(self.url)
        for template in ('trips/dispatcher_control.html', 'trips/includes/dispatcher_board.html', 'includes/dispatcher_header.html',
                         'includes/dispatcher_nav.html', 'trips/includes/dispatcher_equipment_detail.html'):
            self.assertTemplateUsed(response, template)
        for marker in ('data-dispatcher-excavator-garage', 'dispatcher-truck-garage',
                       'data-dispatcher-equipment-search', 'data-gd-equipment-detail', 'href="#shift"'):
            self.assertContains(response, marker)
        for marker in ('data-dispatcher-drag', 'data-dispatcher-drop', 'draggable="true"', '<form',
                       'data-gd-detail-employee', 'data-gd-detail-settings', 'data-truck-transfer-states',
                       'dispatcher-board-dnd-v1.js', 'dispatcher-board-actions-v1.js', 'dispatcher-board-mutations-v1.js',
                       'dispatcher-transport-v1.js', 'data-complex-slots', 'href="/dispatcher/', 'data-dispatcher-move-url'):
            self.assertNotContains(response, marker)

    def test_shared_url_and_legacy_shortcut_do_not_build_internal_data_or_run_commands(self):
        with patch('trips.views.build_dispatcher_control_read_model') as dashboard, \
                patch('trips.views.reconcile_due_haul_assignments') as reconcile:
            for url in (self.url, self.alias):
                response = self.client.get(url, {'_operational_fragment': 'dispatcher', 'organization': self.other.pk})
                self.assertTemplateUsed(response, 'trips/dispatcher_control.html')
                self.assertContains(response, 'Э-501')
                self.assertNotContains(response, 'Э-802')
                self.assertEqual(self.client.post(url).status_code, 405)
            dashboard.assert_not_called()
            reconcile.assert_not_called()

    def test_both_garages_and_embedded_details_are_limited_to_session_owner(self):
        second = Client()
        self.sign_in(second, self.other_pin)
        reserve = self.excavator('Э-517', self.org)
        other_reserve = self.excavator('Э-817', self.other)

        def truck(number, org, **options):
            return Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number=number,
                                            is_own=False, contractor_organization=org, **options)

        free = truck('С-155', self.org)
        assigned = truck('С-156', self.org)
        other_free = truck('С-855', self.other)
        other_assigned = truck('С-856', self.other)
        truck('С-157', self.org, is_active=False)
        for item in (assigned, other_assigned, self.truck):
            HaulAssignment.objects.create(excavator=self.a, truck=item, status='accepted')

        with patch('trips.contractor_dispatcher.timezone.now', return_value=self.now):
            for headers in ({}, {'X-Contractor-Board': 'refresh'}):
                for client, excavator, parked, trucks, hidden in (
                    (self.client, self.a, reserve, [free], [self.b, other_reserve, other_free, other_assigned]),
                    (second, self.b, other_reserve, [other_free, other_assigned], [self.a, reserve, free, assigned]),
                ):
                    response = client.get(self.url, {'organization': self.other.pk}, headers=headers)
                    dashboard = response.context['dispatcher_dashboard']
                    self.assertEqual([x['card_id'] for x in dashboard['excavator_garage_tiles']], [str(parked.pk)])
                    self.assertCountEqual([x['name'] for x in dashboard['board_truck_garage_tiles']],
                                          [t.garage_number for t in trucks])
                    expected = [parked, *trucks]
                    if client is self.client:
                        expected.append(assigned)
                        rack = dashboard['complex_zones'][0]['board_truck_tiles']
                        self.assertEqual(len(rack), 3)
                        self.assertEqual([x['name'] for x in rack if 'card_id' in x], [assigned.garage_number])
                    complex_id = f'complex-equipment-{excavator.pk}'
                    self.assertEqual(dashboard['complex_zones'][0]['card_id'], complex_id)
                    self.assertEqual(set(dashboard['equipment_cards']), {'shift', complex_id, *(str(x.pk) for x in expected)})
                    for item in [*hidden, self.truck]:
                        self.assertNotContains(response, item.garage_number)
                    self.assertNotContains(response, 'С-157')
                    self.assertNotContains(response, 'Э-901')

        free.contractor_organization = self.other
        free.save()
        response = self.client.get(self.url, headers={'X-Contractor-Board': 'refresh'})
        self.assertNotContains(response, free.garage_number)
        self.assertNotIn(str(free.pk), response.context['dispatcher_dashboard']['equipment_cards'])

    def test_internal_dispatcher_keeps_commands_but_cannot_refresh_a_contractor_tab(self):
        limited = self.client.get(self.url)
        dispatcher = Employee.objects.create(full_name='Диспетчер карьера', phone='79990000833', status=Employee.Status.ACTIVE)
        role = Role.objects.get_or_create(code='dispatcher', defaults={'name': 'Диспетчер'})[0]
        access = EmployeeAccess.objects.create(employee=dispatcher, role=role, access_code='919191',
                                               status=EmployeeAccess.Status.ACTIVATED, activated_at=timezone.now())
        self.client.post('/logout/')
        self.client.post(reverse('login'), {
            'phone': dispatcher.phone, 'access_code': access.access_code, 'action': 'login',
        })
        self.assertEqual(self.client.session.get('employee_access_id'), access.pk)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'trips/dispatcher_control.html')
        self.assertContains(response, 'data-dispatcher-move-url')
        for marker in ('data-gd-excavator-shift', 'data-gd-ex-recent', 'data-gd-ex-plan',
                       'dispatcher-excavator-report-v1.js'):
            self.assertContains(response, marker)
            self.assertContains(limited, marker)
        for marker in ('data-gd-face-toggle', 'data-gd-detail-settings', 'data-gd-detail-manual-trip'):
            self.assertContains(response, marker)
            self.assertNotContains(limited, marker)
        self.assertContains(response, 'dispatcher-board-v1.js')
        self.assertNotContains(response, 'contractor-dispatcher-v1.js')
        # Сравниваем и версии. Новые общие компоненты пульта должны доходить до обеих ролей.
        internal_only = {
            'dispatcher-duty-offline.js', 'dispatcher-free-bucket-v1.css', 'dispatcher-free-bucket-v1.js',
            'dispatcher-sounds-v1.js',
            'dispatcher-transport-v1.js', 'dispatcher-haul-assignment-state-v1.js',
            'dispatcher-board-dnd-v1.js', 'dispatcher-board-mutations-v1.js', 'dispatcher-board-actions-v1.js',
            'dispatcher-fragment-reconciler-v1.js',
        }

        def board_assets(page):
            return re.findall(r'(?:src|href)="[^"]*/(dispatcher-[^"/?]+\.(?:js|css))([^"]*)"', page.content.decode())

        shared = [item for item in board_assets(response) if item[0] not in internal_only]
        self.assertIn('dispatcher-control-v1.js', dict(shared))
        self.assertIn('dispatcher-board-v1.js', dict(shared))
        self.assertEqual(board_assets(limited), shared)
        for page in (response, limited):
            for name in ('trips/dispatcher_control.html', 'trips/includes/dispatcher_board.html',
                         'includes/dispatcher_header.html', 'includes/dispatcher_header_runtime.js',
                         'trips/includes/dispatcher_equipment_detail.html'):
                self.assertTemplateUsed(page, name, count=1)
            self.assertNotContains(page, 'contractor-dispatcher-v1.')
        self.assertContains(limited, 'data-dispatcher-embedded-cards="true"')
        self.assertNotContains(response, 'data-dispatcher-embedded-cards="true"')
        self.assertEqual(self.client.get(self.url, headers={'X-Contractor-Board': 'refresh'}).status_code, 403)
        self.assertEqual(self.client.get(self.alias).status_code, 403)

    def test_shared_board_is_not_an_offline_fallback_for_another_role(self):
        script = Client().get(reverse('dispatcher_service_worker')).content.decode()
        assets = script.split('const CORE_ASSETS = [', 1)[1].split('];', 1)[0]
        self.assertNotIn('APP_SHELL_URL', assets)
        self.assertNotIn('networkFirst(request, APP_SHELL_URL)', script)
        self.assertRegex(script, r'url\.pathname === APP_SHELL_URL\) \{[^}]*networkOnly\(request\)')
        self.assertIn('cache.delete(key)', script)

    def test_second_organization_and_empty_fleet(self):
        other = Client()
        self.sign_in(other, self.other_pin)
        response = other.get(self.url)
        self.assertContains(response, 'Э-802')
        self.assertNotContains(response, 'Э-501')
        self.a.is_active = False
        self.a.save()
        response = self.client.get(self.url)
        self.assertContains(response, 'Нет закреплённых экскаваторов')
        self.assertNotContains(response, 'Э-802')
        self.assertEqual(response.context['totals']['count'], 0)

    def test_previous_machine_pin_cannot_expose_work_after_owner_change(self):
        self.b.contractor_organization = self.org
        self.b.save()
        context = board_context(self.org, self.now)
        self.assertEqual(len(context['cards']), 2)
        self.assertFalse(context['cards'][1]['open'])
        self.assertEqual(context['cards'][1]['events'], [])
        self.assertEqual(context['totals']['volume'], '36')

    def test_expired_contract_blocks_both_refresh_and_new_login(self):
        headers = {'X-Contractor-Board': 'refresh'}
        self.org.contract_valid_until = self.today - timedelta(days=1)
        self.org.save()
        self.assertEqual(self.client.get(self.url, headers=headers).status_code, 403)
        self.assertEqual(Client().post(self.login_url, {'pin': self.pin}).status_code, 400)
        self.assertEqual(self.client.post('/apps/choose/', {'role_code': CONTRACTOR_DISPATCHER}).status_code, 403)
        self.assertContains(self.client.get(self.url, follow=True), 'PIN организации')

    def test_no_access_to_internal_routes_or_mutations(self):
        for url in ('/dispatcher/control/truck/assign/', '/reports/shift-analytics/', '/reports/shift-analytics/export/',
                    '/realtime/state/', f'/dispatcher/control/card/equipment/{self.b.pk}/'):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.assertEqual(self.client.post('/dispatcher/shift/toggle/').status_code, 403)
        self.assertEqual(self.client.post(self.url).status_code, 405)
        self.assertRedirects(Client().get(self.alias), self.login_url, fetch_redirect_response=False)
        self.assertEqual(Client().get(self.url, headers={'X-Contractor-Board': 'refresh'}).status_code, 401)

    def test_common_entry_and_app_install(self):
        response = Client().get(self.login_url)
        self.assertContains(response, 'PIN организации')
        self.assertNotContains(response, 'name="phone"')
        self.assertNotContains(response, 'name="access_code"')
        self.assertRedirects(self.client.get('/home/'), self.url, fetch_redirect_response=False)
        manifest = self.client.get('/contractor/manifest.webmanifest').json()
        self.assertEqual(manifest['scope'], '/contractor/')
        self.assertEqual(manifest['start_url'], self.alias)
        self.assertEqual(self.client.get('/contractor/sw.js').status_code, 200)
        app = get_role_app(CONTRACTOR_DISPATCHER)
        self.assertNotEqual(app.icon_slug, get_role_app('dispatcher').icon_slug)
        self.assertIn(app.icon_192_url, {icon['src'] for icon in manifest['icons']})
        for page in (response, self.client.get(self.alias), self.client.get(self.url)):
            self.assertContains(page, f'href="{app.icon_180_url}"')
            self.assertContains(page, f'href="{app.icon_192_url}"')

    def test_staff_or_ordinary_excavator_session_has_no_right_to_board(self):
        employee = Employee.objects.create(
            full_name='Штатный сотрудник', phone='+79990000933', status=Employee.Status.ACTIVE,
        )
        access = EmployeeAccess.objects.create(
            employee=employee, role=self.role, access_code='123456',
            status=EmployeeAccess.Status.ACTIVATED, activated_at=timezone.now(),
        )
        client = Client()
        response = client.post(self.login_url, {
            'phone': employee.phone, 'access_code': '123456', 'action': 'login',
        })
        self.assertNotContains(response, 'Э-501', status_code=400)
        self.assertNotIn('employee_access_id', client.session)
        access.role = Role.objects.get_or_create(
            code='excavator_operator', defaults={'name': 'Машинист'},
        )[0]
        access.save()
        session = client.session
        session['employee_access_id'] = access.id
        session.save()
        self.assertEqual(client.get(self.alias).status_code, 403)
        self.assertEqual(client.post(self.copy_url(self.org)).status_code, 403)
        for headers in ({}, {'X-Contractor-Board': 'refresh'}):
            self.assertEqual(client.get(self.preview_url(self.org), headers=headers).status_code, 403)
        self.assertNotContains(client.get(self.url, follow=True), 'Э-501')

    def test_organization_suspended_while_board_is_open(self):
        self.org.is_active = False
        self.org.save()
        self.assertEqual(self.client.get(self.url, headers={'X-Contractor-Board': 'refresh'}).status_code, 403)

    def test_named_contractor_operator_and_mismatched_trip(self):
        self.shift.employee = self.employee
        self.shift.save()
        self.load(self.shift, 72)
        card = board_context(self.org, self.now)['cards'][0]
        self.assertEqual(card['volume'], '72')
        self.assertEqual(card['events'], [])
        self.assertTrue(card['open'])

    def test_closed_shift_keeps_own_production_and_old_or_unlinked_facts_are_excluded(self):
        old = self.load(self.shift, 45)
        Trip.objects.filter(pk=old.pk).update(loaded_at=self.start - timedelta(minutes=1))
        orphan = self.load(self.shift, 65)
        Trip.objects.filter(pk=orphan.pk).update(loading_shift=None)
        self.shift.closed_at = self.now - timedelta(minutes=5)
        self.shift.save()
        card = board_context(self.org, self.now)['cards'][0]
        self.assertFalse(card['open'])
        self.assertEqual(card['volume'], '36')
        self.assertEqual(card['idle'], '22 мин')
        report = card['excavator_shift']
        self.assertEqual(len(report['trips']), 1)
        self.assertEqual(report['downtimes']['rows'][0]['seconds'], 22 * 60)
        self.assertTrue(report['downtimes']['rows'][0]['ended'])
        self.assertIsNone(card['active'])

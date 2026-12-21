from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from assignments.models import AssignmentStatus, EquipmentAssignment, ExcavatorPlacement, HaulAssignment
from assignments.test_work_assignments import WorkAssignmentFixtureMixin
from core.models import OfflineFieldEvent
from core.offline_sync import _conflict
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, RockType, TruckCapacityRule
from shifts.models import EmployeeShift
from trips.models import Trip, TripStatus
from trips.views import get_operational_state_version

from .excavator_machine_access import MAX_LOGIN_FAILURES, _pin_digest, machine_access_queryset, machine_actor_key
from .auth_journal import SUCCESS, admin_actions
from .models import AdminActionLog, ContractorOrganization, Employee, EmployeeAccess, Role
from .work_profiles import eligible_employee_ids_for_work_role


@override_settings(
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'test-machine-pin'}},
)
class ExcavatorMachineAccessTests(WorkAssignmentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        company = ContractorOrganization.objects.create(name='Подрядчик ТМС')
        self.machine = self.create_machine('ТМС 528', company)
        self.other_machine = self.create_machine('ТМС-530', company)
        admin_role = Role.objects.create(code='admin', name='Системный администратор')
        self.admin = self.create_employee_with_access('Ответственный', admin_role, '981234')
        self.admin_client = self.authenticated_client(self.admin, admin_role)
        self.login = reverse('machine_excavator_login')

    def create_machine(self, number, company):
        return Equipment.objects.create(
            garage_number=number, equipment_type=self.excavator_type, model=self.excavator_model,
            is_own=False, contractor_organization=company,
        )

    def machine_card_url(self, machine):
        return reverse('system_admin_reference_detail', args=['equipment']) + f'?edit={machine.pk}'

    def pin_post(self, machine, action, *, legacy_url=None):
        url = self.machine_card_url(machine)
        revision = self.admin_client.get(url).context['machine_pin']['revision']
        return self.admin_client.post(legacy_url or url, {
            'action' if legacy_url else 'machine_pin_action': action,
            'machine_pin_revision': revision,
        })

    def issue(self, machine, shift='both'):
        url = self.machine_card_url(machine)
        response = self.pin_post(machine, f'issue:{shift}')
        self.assertRedirects(response, url + '#contractor-machine-pin')
        self.assertIn('no-store', response['Cache-Control'])
        card = self.admin_client.get(url)
        self.assertTemplateUsed(card, 'users/system_admin_reference_detail.html')
        self.assertIn('no-store', card['Cache-Control'])
        pins = self.visible_pins(card)
        for pin in pins.values():
            self.assertRegex(pin, r'^[0-9]{6}$')
            self.assertContains(card, pin)
        self.assertTrue({'day', 'night'}.issubset(pins) if shift == 'both' else shift in pins)
        return pins if shift == 'both' else pins[shift]

    def test_watch_machine_from_live_monitor_without_taking_over(self):
        from .excavator_machine_access import machine_workplace

        for shift, pin in self.issue(self.machine).items():
            crew = Client()
            self.assertRedirects(crew.post(self.login, {'pin': pin}), reverse('excavator_work'))
            access_id = crew.session['employee_access_id']
            self.assertEqual(crew.post(reverse('application_session_heartbeat'), {
                'path': reverse('excavator_work'),
            }, HTTP_HOST='excavator.localhost').status_code, 204)
            monitor = self.admin_client.get(reverse('system_admin_live_monitor'))
            row = next(row for card in monitor.context['app_cards'] for row in card['rows']
                       if row['access'] and row['access'].pk == access_id)
            self.assertTrue(row['observe_url'])
            self.assertFalse(row['control_url'])
            response = self.admin_client.get(row['observe_url'], follow=True)
            self.assertEqual(response.status_code, 200)
            request = response.wsgi_request
            self.assertTrue(request.observer_mode)
            workplace = machine_workplace(request, request.observer_access)
            self.assertEqual(workplace.equipment, self.machine)
            self.assertEqual(workplace.shift_type, shift)
            self.assertContains(response, self.machine.garage_number)
            self.assertEqual(self.admin_client.post(row['observe_url']).status_code, 403)
            self.assertNotIn('contractor_excavator_id', self.admin_client.session)
            self.assertEqual(crew.get(reverse('excavator_work')).status_code, 200)

    def visible_pins(self, card):
        return {row['shift']: row['pin'] for row in card.context['machine_pin']['pin_rows'] if row['pin']}

    def open_shift(self, client, action_id, **payload):
        return client.post(reverse('excavator_shift_action'), {
            'action': 'open', 'fuel': '480', 'engine_hours': '80',
            'client_action_id': action_id, **payload,
        }, content_type='application/json')

    def machine_shift_open_event(self, equipment, occurred_at):
        return {
            'event_id': 'contractor-local-shift',
            'event_type': 'excavator.shift.opened',
            'format_version': 1,
            'occurred_at': occurred_at.isoformat(),
            'sequence': 1,
            'equipment_id': equipment.pk,
            'payload': {
                'local_shift_id': 'contractor-local-shift',
                'fuel': '480',
                'engine_hours': '80',
            },
        }

    def sync_machine_events(self, client, events, *, device_id='contractor-test-device'):
        response = client.post(reverse('offline_events_sync'), {
            'format_version': 1,
            'role_code': 'excavator_operator',
            'device_id': device_id,
            'events': events,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['results']

    def test_machine_shift_and_downtime_sync_to_the_read_only_board(self):
        machine = self.other_machine
        ExcavatorPlacement.objects.create(excavator=machine, zone=ExcavatorPlacement.Zone.ACTIVE)
        crew = Client()
        self.assertRedirects(crew.post(self.login, {'pin': self.issue(machine, 'day')}), reverse('excavator_work'))
        machine_access = machine_access_queryset(machine, 'day').get()
        self.assertFalse(EquipmentAssignment.objects.filter(employee=machine_access.employee).exists())

        opened_at = timezone.now() - timedelta(minutes=5)
        opened = self.machine_shift_open_event(machine, opened_at)
        # The authenticated shift PIN determines the shift, not the phone's claimed type.
        opened['payload']['shift_type'] = 'night'
        reason = DowntimeReason.objects.create(
            name='Тестовый простой экскаватора', equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
        )
        started = {
            'event_id': 'contractor-local-downtime',
            'event_type': 'excavator.downtime.started',
            'format_version': 1,
            'occurred_at': (opened_at + timedelta(minutes=1)).isoformat(),
            'sequence': 2,
            'equipment_id': machine.pk,
            'depends_on': [opened['event_id']],
            'local_downtime_id': 'contractor-local-downtime',
            'payload': {'local_shift_id': opened['event_id'], 'reason_id': reason.pk},
        }
        events = [opened, started]

        results = self.sync_machine_events(crew, events)
        self.assertEqual([item['status'] for item in results], ['accepted', 'accepted'], results)
        shift = EmployeeShift.objects.get(employee=machine_access.employee, equipment=machine)
        self.assertEqual(shift.shift_type, 'day')
        self.assertEqual(shift.opened_at, opened_at)
        self.assertEqual(results[0]['server_ids']['shift_id'], shift.pk)
        self.assertEqual(results[1]['server_ids']['shift_id'], shift.pk)
        self.assertEqual(
            [item['status'] for item in self.sync_machine_events(crew, events)],
            ['deduplicated', 'deduplicated'],
        )
        downtime = DowntimeEvent.objects.get(equipment=machine, reason=reason)
        self.assertIsNone(downtime.ended_at)

        deputy_role = Role.objects.get(code='deputy_mining_manager')
        deputy = self.create_employee_with_access('Заместитель', deputy_role, '610001')
        viewer = self.authenticated_client(deputy, deputy_role)
        detail = viewer.get(reverse('deputy_dispatcher_equipment_detail', args=['complex', machine.pk]), {
            'state_version': get_operational_state_version(),
            'excavator': machine.pk,
        })
        self.assertEqual(detail.status_code, 200, detail.content)
        card = detail.json()['card']
        self.assertEqual(card['shift']['id'], shift.pk)
        self.assertTrue(card['downtime']['active'])
        self.assertEqual(card['downtime']['event_id'], downtime.pk)

    def store_refused_opening(self, client, event, *dependents):
        def old_assignment_check(*args, **kwargs):
            _conflict('assignment_not_available', 'Тестовый отказ прежней версии.')

        with patch('core.offline_sync._process_excavator_shift_opened', side_effect=old_assignment_check):
            responses = self.sync_machine_events(client, [event, *dependents])
        self.assertEqual(responses[0]['code'], 'assignment_not_available')
        self.assertEqual([row['code'] for row in responses[1:]], ['dependency_rejected'] * len(dependents))
        return OfflineFieldEvent.objects.get(event_id=event['event_id'])

    @patch('django.utils.timezone.now', return_value=datetime(2026, 12, 6, 4, tzinfo=datetime_timezone.utc))
    def test_reconciles_original_opening_and_queued_downtime_without_copying_trips(self, _now):
        machine = self.other_machine
        ExcavatorPlacement.objects.create(excavator=machine, zone=ExcavatorPlacement.Zone.ACTIVE)
        crew = Client()
        self.assertRedirects(crew.post(self.login, {'pin': self.issue(machine, 'day')}), reverse('excavator_work'))
        original = self.machine_shift_open_event(machine, timezone.now() - timedelta(hours=6, minutes=14))
        reason = DowntimeReason.objects.create(
            name='Простой на стенде', equipment_type=self.excavator_type, show_for_excavator_operator=True,
        )
        downtime_opening = {
            'event_id': 'reconcile-queued-downtime', 'event_type': 'excavator.downtime.started',
            'format_version': 1, 'sequence': 2, 'equipment_id': machine.pk,
            'occurred_at': (timezone.now() - timedelta(minutes=8)).isoformat(),
            'depends_on': [original['event_id']], 'local_downtime_id': 'reconcile-queued-downtime',
            'payload': {'local_shift_id': original['event_id'], 'reason_id': reason.pk},
        }
        trip = Trip.objects.create(
            excavator=machine, truck=self.truck_1, driver=self.driver,
            rock_type=RockType.objects.create(name='Порода тест'),
            dump_point=DumpPoint.objects.create(name='Отвал тест'),
            status=TripStatus.COMPLETED, loaded_at=timezone.now() - timedelta(hours=1),
            completed_at=timezone.now() - timedelta(minutes=20), load_time_source='driver_device',
        )
        trip_before = Trip.objects.filter(pk=trip.pk).values().get()
        receipt = self.store_refused_opening(crew, original, downtime_opening)
        self.assertEqual(self.sync_machine_events(crew, [original])[0]['code'], 'assignment_not_available')
        deputy_role = Role.objects.get(code='deputy_mining_manager')
        deputy = self.create_employee_with_access('Тестовый заместитель', deputy_role, '610005')
        viewer = self.authenticated_client(deputy, deputy_role)
        board = viewer.get(reverse('deputy_dispatcher_control'))
        card = next(row for row in board.context['dispatcher_dashboard']['complex_cards'] if row['excavator'].pk == machine.pk)
        self.assertFalse(card['has_current_shift'])
        self.assertTrue(card['opening_unconfirmed'])
        self.assertTrue('Открытие не подтверждено' in board.content.decode(), 'Отказ не виден в HTML пульта.')

        reconciliation = {**original, 'reconcile_excavator_opening': True}
        with patch('core.offline_sync._process_excavator_shift_opened', side_effect=TimeoutError):
            retry = self.sync_machine_events(crew, [reconciliation])[0]
        self.assertEqual((retry['status'], retry['code']), ('retry', 'concurrent_state_retry'))
        receipt.refresh_from_db()
        self.assertEqual(receipt.error_code, 'assignment_not_available')

        # The client may lose this response after the database commit.
        accepted = self.sync_machine_events(crew, [reconciliation])[0]
        self.assertEqual(accepted['status'], 'accepted', accepted)
        self.assertEqual(accepted['conflict_recovery']['reason'], 'excavator_opening_reconciled')
        results = self.sync_machine_events(crew, [reconciliation, downtime_opening])
        self.assertEqual([row['status'] for row in results], ['deduplicated', 'accepted'], results)
        shift = EmployeeShift.objects.get(equipment=machine, closed_at__isnull=True)
        self.assertEqual(shift.opened_at, datetime.fromisoformat(original['occurred_at']))
        self.assertEqual(shift.shift_type, 'day')
        self.assertEqual(receipt.received_at.isoformat(), accepted['server_received_at'])
        for result in results:
            self.assertEqual(result['server_ids']['shift_id'], shift.pk)
        self.assertEqual(DowntimeEvent.objects.filter(equipment=machine, reason=reason).count(), 1)
        self.assertEqual(self.sync_machine_events(crew, [downtime_opening])[0]['status'], 'deduplicated')
        self.assertEqual(list(Trip.objects.filter(excavator=machine).values()), [trip_before])
        receipt.refresh_from_db()
        self.assertEqual(receipt.shift_id, shift.pk)

        board = viewer.get(reverse('deputy_dispatcher_control'))
        self.assertFalse('Открытие не подтверждено' in board.content.decode(), 'Пульт сохранил плашку после приёма.')
        self.assertEqual([row.pk for row in board.context['open_shifts'] if row.equipment_id == machine.pk], [shift.pk])

    @patch('django.utils.timezone.now', return_value=datetime(2026, 12, 6, 4, tzinfo=datetime_timezone.utc))
    def test_reconciliation_requires_original_receipt_device_machine_and_current_watch(self, _now):
        machine = self.other_machine
        crew = Client()
        self.assertRedirects(crew.post(self.login, {'pin': self.issue(machine, 'day')}), reverse('excavator_work'))
        opening = self.machine_shift_open_event(machine, timezone.now() - timedelta(minutes=30))
        reconciliation = {**opening, 'reconcile_excavator_opening': True}
        result = self.sync_machine_events(crew, [reconciliation])[0]
        self.assertEqual(result['code'], 'opening_receipt_missing')
        self.assertFalse(OfflineFieldEvent.objects.filter(event_id=opening['event_id']).exists())
        self.store_refused_opening(crew, opening)

        self.assertEqual(self.sync_machine_events(crew, [reconciliation], device_id='other-device-id')[0]['code'],
                         'event_id_reused')
        changed = {**reconciliation, 'payload': {**opening['payload'], 'fuel': '520'}}
        self.assertEqual(self.sync_machine_events(crew, [changed])[0]['code'], 'event_id_reused')
        other_crew = Client()
        self.assertRedirects(other_crew.post(self.login, {'pin': self.issue(self.machine, 'day')}),
                             reverse('excavator_work'))
        self.assertEqual(self.sync_machine_events(other_crew, [reconciliation])[0]['code'], 'event_id_reused')
        night_crew = Client()
        self.assertRedirects(night_crew.post(self.login, {'pin': self.issue(machine, 'night')}),
                             reverse('excavator_work'))
        self.assertEqual(self.sync_machine_events(night_crew, [reconciliation])[0]['code'], 'event_id_reused')

        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(hours=8)):
            later = self.sync_machine_events(crew, [reconciliation])[0]
        self.assertEqual(later['code'], 'opening_reconciliation_unavailable')
        self.assertFalse(EmployeeShift.objects.filter(equipment__in=[machine, self.machine]).exists())
        self.assertEqual(OfflineFieldEvent.objects.get(event_id=opening['event_id']).error_code,
                         'assignment_not_available')

        self.pin_post(machine, 'disable:day')
        response = crew.post(reverse('offline_events_sync'), {
            'format_version': 1, 'role_code': 'excavator_operator',
            'device_id': 'contractor-test-device', 'events': [reconciliation],
        }, content_type='application/json')
        self.assertIn(response.status_code, {401, 409})
        self.assertFalse(EmployeeShift.objects.filter(equipment=machine).exists())

    @patch('django.utils.timezone.now', return_value=datetime(2026, 12, 6, 4, tzinfo=datetime_timezone.utc))
    def test_reconciliation_cannot_create_an_earlier_opening_over_an_accounted_shift(self, _now):
        machine = self.other_machine
        crew = Client()
        self.assertRedirects(crew.post(self.login, {'pin': self.issue(machine, 'day')}), reverse('excavator_work'))
        opening = self.machine_shift_open_event(machine, timezone.now() - timedelta(hours=3))
        self.store_refused_opening(crew, opening)
        accepted = self.open_shift(crew, 'separate-actual-opening')
        self.assertEqual(accepted.status_code, 200)
        shift = EmployeeShift.objects.get(pk=accepted.json()['shift_id'])
        shift.closed_at = timezone.now() + timedelta(seconds=1)
        shift.save(update_fields=['closed_at'])

        result = self.sync_machine_events(crew, [{**opening, 'reconcile_excavator_opening': True}])[0]
        self.assertEqual(result['code'], 'opening_reconciliation_overlaps_shift')
        self.assertEqual(list(EmployeeShift.objects.filter(equipment=machine).values_list('pk', flat=True)), [shift.pk])

    def test_machine_shift_sync_refuses_another_machine(self):
        crew = Client()
        self.assertRedirects(crew.post(self.login, {'pin': self.issue(self.machine, 'day')}), reverse('excavator_work'))
        forged_opening = self.machine_shift_open_event(self.other_machine, timezone.now())

        result = self.sync_machine_events(crew, [forged_opening])[0]

        self.assertEqual((result['status'], result['code']), ('conflict', 'equipment_context_changed'))
        self.assertFalse(EmployeeShift.objects.filter(equipment__in=[self.machine, self.other_machine]).exists())

    def test_android_apk_startup_can_open_the_contractor_login(self):
        contractor_path = reverse('machine_excavator_login')
        native = Client(HTTP_HOST='excavator.localhost', HTTP_USER_AGENT='Android CopperResourcesNative/excavator/0.1.37')
        app_start = native.get(reverse('excavator_work'), follow=True)
        self.assertContains(app_start, f'href="{contractor_path}">Вход для подрядчиков')

        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            apk_dir = Path(media) / 'apk'
            apk_dir.mkdir()
            (apk_dir / 'excavator-0.1.37.apk').touch()
            (apk_dir / 'excavator-update.json').write_text(
                '{"schemaVersion":1,"profile":"excavator","versionCode":63,"versionName":"0.1.37"}',
                encoding='utf-8',
            )
            android = Client(HTTP_HOST='excavator.localhost', HTTP_USER_AGENT='Android Chrome')
            iphone = Client(HTTP_HOST='excavator.localhost', HTTP_USER_AGENT='iPhone Safari')
            self.assertContains(android.get(contractor_path), 'href="/media/apk/excavator-0.1.37.apk" download')
            self.assertNotContains(iphone.get(contractor_path), 'Скачать APK')
            self.assertNotContains(native.get(contractor_path), 'Скачать APK')

            pin = self.issue(self.machine, 'day')
            self.assertRedirects(native.post(contractor_path, {'pin': pin}), reverse('excavator_work'))
            self.assertContains(native.get(reverse('excavator_work')), self.machine.garage_number)

    def test_machine_login_open_load_close_without_personnel_assignment(self):
        pin = self.issue(self.machine, 'night')
        access = machine_access_queryset(self.machine, 'night').get()
        crew = Client()
        self.assertContains(crew.get(self.login), 'Вход подрядчиков')
        self.assertNotContains(crew.get(self.login), 'name="phone"')
        self.assertRedirects(crew.post(self.login, {'pin': pin}), reverse('excavator_work'))
        self.assertNotEqual(access.access_code, pin)
        self.assertFalse(access.employee.phone)
        self.assertNotIn(access.employee_id, eligible_employee_ids_for_work_role('excavator_operator'))
        self.assertFalse(EquipmentAssignment.objects.filter(employee=access.employee).exists())
        self.assertNotContains(self.admin_client.get(reverse('system_admin_employees')), 'ТМС 528')

        self.assertContains(crew.get(reverse('excavator_work')), 'ТМС 528')
        opened = self.open_shift(crew, 'tms528-open', excavator_id=self.other_machine.pk, shift_type='day')
        self.assertEqual(opened.status_code, 200, opened.content)
        shift = EmployeeShift.objects.get(pk=opened.json()['shift_id'])
        self.assertEqual((shift.equipment, shift.shift_type), (self.machine, 'night'))

        rock = RockType.objects.create(name='Руда', density='2.5', loosening_factor='1')
        dump = DumpPoint.objects.create(name='ККД')
        TruckCapacityRule.objects.create(equipment_model=self.truck_model, rock_type=rock, volume_m3='51.25')
        assignment = HaulAssignment.objects.create(
            truck=self.truck_1, excavator=self.machine, status=AssignmentStatus.ACCEPTED,
            assigned_by=self.admin,
        )
        EmployeeShift.objects.create(
            employee=self.driver, equipment=self.truck_1, opened_at=timezone.now(),
            shift_type='night', workplace_code='driver',
        )
        load = crew.post(reverse('excavator_truck_loaded'), {
            'client_action_id': 'tms528-load', 'truck_id': self.truck_1.pk,
            'assignment_id': assignment.pk, 'rock_type_id': rock.pk, 'dump_point_id': dump.pk,
            'loading_horizon': '125', 'loading_block': '4',
        }, content_type='application/json')
        self.assertEqual(load.status_code, 200, load.content)
        trip = Trip.objects.get(pk=load.json()['trip_id'])
        self.assertEqual((trip.excavator, trip.loading_shift, trip.volume_m3), (self.machine, shift, Decimal('51.25')))
        closed = crew.post(reverse('excavator_shift_action'), {
            'action': 'close', 'shift_id': shift.pk, 'client_action_id': 'tms528-close',
            'fuel': '460', 'engine_hours': '81',
        }, content_type='application/json')
        self.assertEqual(closed.status_code, 200, closed.content)
        shift.refresh_from_db()
        self.assertIsNotNone(shift.closed_at)
        self.assertFalse(EquipmentAssignment.objects.filter(employee=access.employee).exists())

    def test_pin_isolated_by_machine_and_reset_revokes_active_session(self):
        # The second random draw collides with another machine's PIN and is retried.
        with patch('users.excavator_machine_access.secrets.randbelow', side_effect=[129835, 129835, 725498, 834925]):
            first_pin = self.issue(self.machine, 'day')
            other_pin = self.issue(self.other_machine, 'day')
            self.assertNotEqual(first_pin, other_pin)
            first = Client()
            other = Client()
            self.assertRedirects(first.post(self.login, {'pin': first_pin}), reverse('excavator_work'))
            earlier_shift = self.open_shift(first, 'tms528-before-pin-reset').json()['shift_id']
            self.assertRedirects(other.post(self.login, {
                'pin': other_pin,
            }), reverse('excavator_work'))
            new_pin = self.issue(self.machine, 'day')
        self.assertEqual(self.open_shift(first, 'stale-login').status_code, 409)
        self.assertEqual(first.post(self.login, {'pin': first_pin}).status_code, 400)
        self.assertRedirects(first.post(self.login, {'pin': new_pin}), reverse('excavator_work'))
        self.assertEqual(first.get(reverse('excavator_work')).context['open_shift'].pk, earlier_shift)
        opened = self.open_shift(other, 'tms530-open')
        self.assertEqual(opened.status_code, 200, opened.content)
        self.assertEqual(opened.json()['equipment_id'], self.other_machine.pk)

    def test_guesses_are_limited_and_only_admin_can_issue(self):
        pin = self.issue(self.machine, 'night')
        crew = Client()
        issue = self.machine_card_url(self.machine)
        self.assertEqual(crew.post(issue, {'machine_pin_action': 'issue:both'}).status_code, 404)
        self.assertNotContains(crew.get(issue, follow=True), pin)
        old_manage = reverse('machine_excavator_manage', args=[self.machine.pk])
        self.assertEqual(crew.post(old_manage, {'action': 'issue:both'}).status_code, 404)
        wrong = '123456' if pin != '123456' else '987654'
        for _ in range(MAX_LOGIN_FAILURES):
            self.assertEqual(crew.post(self.login, {'pin': wrong}).status_code, 400)
        self.assertEqual(Client().post(self.login, {'pin': pin}).status_code, 429)

    def test_short_pin_and_old_encrypted_pin_preserve_leading_zeroes(self):
        from .excavator_machine_access import _protected_shift_pin, shift_actor_key

        page = self.client.get(self.login)
        self.assertContains(page, 'PIN смены · 6 цифр')
        self.assertContains(page, 'Старый PIN из 10 цифр')
        with patch('users.excavator_machine_access.secrets.randbelow', side_effect=[123, 456]):
            pins = self.issue(self.machine)
        self.assertEqual(set(pins.values()), {'000123', '000456'})
        old = '0000000789'
        machine_access_queryset(self.machine, 'night').update(
            access_code=_protected_shift_pin(old, _pin_digest(old), shift_actor_key(self.machine, 'night')),
        )
        card = self.admin_client.get(self.machine_card_url(self.machine))
        self.assertEqual(self.visible_pins(card), {'day': pins['day'], 'night': old})
        self.assertContains(card, 'Заменить на 6 цифр')
        for invalid in ('00078', '000789', '0000789', '000000789', old + '1'):
            self.assertEqual(Client().post(self.login, {'pin': invalid}).status_code, 400)
        for pin in (old, pins['day']):
            self.assertRedirects(Client().post(self.login, {'pin': pin}), reverse('excavator_work'))
        self.issue(self.machine, 'night')
        self.assertEqual(Client().post(self.login, {'pin': old}).status_code, 400)

    def test_both_pins_stay_visible_and_only_selected_shift_changes(self):
        card = self.machine_card_url(self.machine)
        issued = self.issue(self.machine)
        old_day = issued['day']
        machine_access_queryset(self.machine, 'day').update(access_code=_pin_digest(old_day))
        previous_format = self.admin_client.get(card)
        self.assertEqual(self.visible_pins(previous_format), {'night': issued['night']})
        self.assertContains(previous_format, 'Сбросьте PIN один раз')
        self.assertRedirects(Client().post(self.login, {'pin': old_day}), reverse('excavator_work'))

        new_day = self.issue(self.machine, 'day')
        self.assertEqual(self.visible_pins(self.admin_client.get(card)), {'day': new_day, 'night': issued['night']})
        self.assertEqual(Client().post(self.login, {'pin': old_day}).status_code, 400)
        self.assertRedirects(Client().post(self.login, {'pin': new_day}), reverse('excavator_work'))
        self.assertRedirects(Client().post(self.login, {'pin': issued['night']}), reverse('excavator_work'))
        self.assertRedirects(
            self.pin_post(self.machine, 'disable:day'),
            card + '#contractor-machine-pin',
        )
        self.assertEqual(self.visible_pins(self.admin_client.get(card)), {'night': issued['night']})
        for pin in (new_day, issued['night']):
            self.assertFalse(AdminActionLog.objects.filter(new_value__contains=pin).exists())

    def test_replay_and_normal_login_cannot_replace_a_machine_pin(self):
        url = self.machine_card_url(self.machine)
        initial = self.issue(self.machine)
        revision = self.admin_client.get(url).context['machine_pin']['revision']
        payload = {'machine_pin_action': 'issue:day', 'machine_pin_revision': revision}
        self.assertRedirects(self.admin_client.post(url, payload), url + '#contractor-machine-pin')
        issued = self.visible_pins(self.admin_client.get(url))
        self.assertNotEqual(issued['day'], initial['day'])
        self.assertEqual(issued['night'], initial['night'])
        event_count = admin_actions().count()
        logins = AdminActionLog.objects.filter(action_code=SUCCESS, object_type='machine')
        previous_logins = logins.count()

        with self.subTest('repeated POST'):
            self.assertContains(self.admin_client.post(url, payload), 'Карточка доступа обновилась')
            self.assertContains(
                self.admin_client.post(url, {'machine_pin_action': 'issue:day'}),
                'Карточка доступа обновилась',
            )
        with self.subTest('repeated login and card refresh'):
            for _ in range(2):
                self.assertRedirects(
                    Client().post(self.login, {'pin': issued['day']}), reverse('excavator_work'),
                )
                self.assertEqual(self.visible_pins(self.admin_client.get(url)), issued)
        self.assertEqual(admin_actions().count(), event_count)
        self.assertEqual(logins.count(), previous_logins + 2)

    def test_new_contractor_machine_supports_both_shifts_without_a_new_route(self):
        company = ContractorOrganization.objects.create(name='Другой подрядчик')
        machine = self.create_machine('SANY SY750 №105', company)
        card = self.machine_card_url(machine)
        self.assertContains(self.admin_client.get(card), 'PIN подрядной машины')
        self.assertNotContains(self.admin_client.get(self.machine_card_url(self.truck_1)), 'PIN подрядной машины')
        old_manage = reverse('machine_excavator_manage', args=[machine.pk])
        self.assertRedirects(self.admin_client.get(old_manage), card + '&pin=1#contractor-machine-pin')
        legacy_post = self.pin_post(machine, 'disable:day', legacy_url=old_manage)
        self.assertRedirects(legacy_post, card + '#contractor-machine-pin')
        pins = self.issue(machine)
        clients = {shift: Client() for shift in pins}
        for kind, pin in pins.items():
            self.assertRedirects(clients[kind].post(self.login, {'pin': pin}), reverse('excavator_work'))
            self.assertContains(clients[kind].get(reverse('excavator_work')), machine.garage_number)
        self.assertNotEqual(pins['day'], pins['night'])
        opened = self.open_shift(clients['day'], 'new-machine-day', shift_type='night')
        self.assertEqual(opened.status_code, 200, opened.content)
        shift = EmployeeShift.objects.get(pk=opened.json()['shift_id'])
        self.assertEqual((shift.equipment, shift.shift_type), (machine, 'day'))
        self.assertEqual(self.open_shift(clients['night'], 'overlap').status_code, 409)
        forged = clients['night'].post(reverse('excavator_shift_action'), {
            'action': 'close', 'shift_id': shift.pk, 'client_action_id': 'night-closes-day',
            'fuel': '460', 'engine_hours': '81',
        }, content_type='application/json')
        self.assertEqual(forged.status_code, 409)
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_legacy_pin_stays_available_until_old_shift_is_closed_and_admin_disables_it(self):
        employee = Employee.objects.create(
            full_name=self.machine.garage_number,
            personnel_number=machine_actor_key(self.machine.pk),
            status=Employee.Status.ACTIVE,
        )
        old_access = EmployeeAccess.objects.create(
            employee=employee, role=self.excavator_role, access_code=make_password('72493851'),
            status=EmployeeAccess.Status.ACTIVATED,
        )
        old_login = reverse('machine_excavator_legacy_login', args=['528'])
        crew = Client()
        self.assertRedirects(crew.post(old_login, {'pin': '72493851'}), reverse('excavator_work'))
        opened = self.open_shift(crew, 'legacy-open')
        self.assertEqual(opened.status_code, 200, opened.content)
        self.issue(self.machine)
        manage = self.machine_card_url(self.machine)
        self.assertContains(
            self.pin_post(self.machine, 'disable_legacy'),
            'Сначала закройте смену',
        )
        shift = EmployeeShift.objects.get(pk=opened.json()['shift_id'])
        shift.closed_at = timezone.now()
        shift.save(update_fields=['closed_at'])
        self.assertRedirects(
            self.pin_post(self.machine, 'disable_legacy'),
            manage + '#contractor-machine-pin',
        )
        old_access.refresh_from_db()
        self.assertFalse(old_access.is_active)
        self.assertRedirects(crew.get(old_login), self.login)

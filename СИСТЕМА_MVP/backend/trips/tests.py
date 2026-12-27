import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.contrib.staticfiles import finders
from django.db import IntegrityError, connection, transaction
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone

from assignments.models import (
    AssignmentStatus,
    EquipmentAssignment,
    ExcavatorDumpPointSetting,
    ExcavatorPlacement,
    HaulAssignment,
    HaulAssignmentAction,
    HaulAssignmentHandoff,
    HaulAssignmentHandoffStatus,
)
from assignments.services import (
    apply_pending_haul_assignment,
    excavator_load_assignment_queryset,
    projected_haul_assignments,
    reconcile_due_haul_assignments,
    schedule_haul_assignment,
    schedule_haul_release,
)
from core.models import OperationalStateEvent
from users.role_apps import ROLE_APPS_BY_CODE, STATIC_ASSET_RELEASE
from core.production_time import assigned_shift_open_bounds, production_work_date, production_work_date_for_shift
from downtimes.models import DowntimeEvent, DowntimeReason
from references.equipment_states import upsert_default_equipment_states
from references.models import (
    Dormitory,
    DormitoryBlock,
    DormitorySection,
    DumpPoint,
    Equipment,
    EquipmentModel,
    EquipmentState,
    EquipmentType,
    RockType,
    TruckCapacityRule,
)
from shifts.models import (
    EmployeeShift,
    ExcavatorShiftReadingConfirmation,
    EquipmentPlanGroup,
    EquipmentShiftPlan,
    PlanAssignmentStatus,
    PlanCalculationMode,
    ShiftClientAction,
    ShiftPlan,
    ShiftReadingCorrection,
)
from shifts.services import assign_shift_plan_snapshot, progress_cycle_visual_context
from trips.dispatcher_header import open_dispatcher_shift
from trips.dispatcher_excavator_report import dispatcher_excavator_report
from trips.models import DispatcherActionLog, DispatcherActionType, Trip, TripClientAction, TripStatus
from trips.views import (
    build_dispatcher_dashboard_context,
    dispatcher_empty_snapshot_progress,
    excavator_assigned_truck_counts,
    format_dispatcher_plan_number,
    reconcile_excavator_waiting_for_trucks,
    finalize_trip_unloaded,
    get_operational_state_version,
)
from users.models import DriverPrimaryRegistration, Employee, EmployeeAccess, Role


# Версия оболочки живёт в одном месте — role_apps. Жёстко вписанная строка уже
# не раз оставляла набор красным после обычного подъёма версии и маскировала
# настоящие поломки, поэтому тесты берут её оттуда же, откуда её берёт экран.
EXCAVATOR_SHELL_VERSION = ROLE_APPS_BY_CODE['excavator_operator'].shell_version


def excavator_screen_script(*module_names):
    """Вынесенные модули экрана Экскаваторщика как один источник.

    Часть поведения переехала из инлайна шаблона в отдельные файлы статики,
    и в HTML-ответе этих строк больше нет. Проверять поведение надо там, где
    оно теперь живёт, — тем же приёмом, что уже принят для экрана водителя.
    """
    sources = []
    for module_name in module_names:
        module_path = finders.find(f'js/{module_name}')
        assert module_path, f'Не найден статический модуль js/{module_name}'
        with open(module_path, encoding='utf-8') as handle:
            sources.append(handle.read())
    return '\n'.join(sources)


class DispatcherSharedShiftStartTests(TestCase):
    def setUp(self):
        self.dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        self.current_dispatcher = Employee.objects.create(
            full_name='Дежурный диспетчер',
            phone='79000000500',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        self.current_access = EmployeeAccess.objects.create(
            employee=self.current_dispatcher,
            role=self.dispatcher_role,
            access_code='500000',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        session = self.client.session
        session['employee_access_id'] = self.current_access.id
        session['device_kind'] = 'shared'
        session.save()

    def test_shared_desktop_shows_dispatcher_reauth_popup(self):
        response = self.client.get(reverse('dispatcher_control'))

        self.assertContains(response, 'data-shared-shift-login-open')
        self.assertContains(response, 'Вход Горного диспетчера')
        self.assertContains(response, 'код диспетчера')
        self.assertContains(response, 'name="reauth_phone"')
        self.assertContains(response, 'placeholder="999-000-00-00"')
        self.assertContains(response, 'name="reauth_access_code"')
        self.assertContains(response, 'placeholder="00-00-00"')
        self.assertContains(response, 'maxlength="8"')
        self.assertContains(response, 'pattern="[0-9]{2}-[0-9]{2}-[0-9]{2}"')
        self.assertContains(response, 'type="hidden" name="device_kind" value="shared"')
        self.assertNotContains(response, 'shared-shift-device-choice')

    def test_empty_dispatcher_snapshot_uses_night_production_date_after_midnight(self):
        shift = EmployeeShift.objects.create(
            employee=self.current_dispatcher,
            shift_type='night',
            opened_at=datetime(2026, 7, 24, 1, 30, tzinfo=ZoneInfo('Asia/Vladivostok')),
            plan_status='',
        )

        progress = dispatcher_empty_snapshot_progress(shift)

        self.assertEqual(progress['date'], datetime(2026, 7, 23).date())

    def test_personal_dispatcher_session_starts_without_reauth_popup(self):
        session = self.client.session
        session['device_kind'] = 'personal'
        session.save()

        response = self.client.get(reverse('dispatcher_control'))

        self.assertNotContains(response, 'data-shared-shift-login-open')
        self.assertContains(response, 'data-confirm="Начать смену горного диспетчера?"')

        start_response = self.client.post(
            reverse('dispatcher_toggle_shift'),
            {'shift_action': 'start'},
        )
        self.assertEqual(start_response.status_code, 302)
        shift = EmployeeShift.objects.get(
            employee=self.current_dispatcher,
            closed_at__isnull=True,
        )
        self.assertEqual(shift.workplace_code, 'dispatcher')
        self.assertEqual(shift.opened_by, self.current_dispatcher)

    def test_dispatcher_fragment_shift_form_returns_to_full_page(self):
        session = self.client.session
        session['device_kind'] = 'personal'
        session.save()
        EmployeeShift.objects.create(
            employee=self.current_dispatcher,
            workplace_code='dispatcher',
            shift_type='day',
            opened_at=timezone.now(),
            opened_by=self.current_dispatcher,
        )

        response = self.client.get(
            reverse('dispatcher_control'),
            {
                'truck': '7',
                '_operational_fragment': 'dispatcher',
                '_operational_version': '123',
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['contract'], 'operational-fragment-v1')
        self.assertIn('name="next" value="/dispatcher/control/?truck=7"', payload['html'])
        self.assertNotIn('_operational_fragment', payload['html'])
        self.assertNotIn('_operational_version', payload['html'])

    def test_dispatcher_shift_action_strips_fragment_parameters_from_next(self):
        session = self.client.session
        session['device_kind'] = 'personal'
        session.save()
        shift = EmployeeShift.objects.create(
            employee=self.current_dispatcher,
            workplace_code='dispatcher',
            shift_type='day',
            opened_at=timezone.now(),
            opened_by=self.current_dispatcher,
        )

        response = self.client.post(
            reverse('dispatcher_toggle_shift'),
            {
                'shift_action': 'end',
                'next': (
                    f'{reverse("dispatcher_control")}?truck=7&'
                    '_operational_fragment=dispatcher&_operational_version=123'
                ),
            },
        )

        shift.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], f'{reverse("dispatcher_control")}?truck=7')
        self.assertIsNotNone(shift.closed_at)

    def test_dispatcher_shift_action_rejects_external_next_and_referer(self):
        session = self.client.session
        session['device_kind'] = 'personal'
        session.save()

        for payload, referer in (
            ({'shift_action': 'unknown', 'next': 'https://attacker.example/collect'}, ''),
            ({'shift_action': 'unknown', 'next': '//attacker.example/collect'}, ''),
            ({'shift_action': 'unknown'}, 'https://attacker.example/collect'),
            ({'shift_action': 'unknown', 'next': '/dispatcher/control/\r\nLocation: https://attacker.example/'}, ''),
        ):
            with self.subTest(payload=payload, referer=referer):
                response = self.client.post(
                    reverse('dispatcher_toggle_shift'),
                    payload,
                    **({'HTTP_REFERER': referer} if referer else {}),
                )

                self.assertRedirects(response, reverse('dispatcher_control'))

    def test_personal_admin_uses_own_dispatcher_access_without_second_pin(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_access = EmployeeAccess.objects.create(
            employee=self.current_dispatcher,
            role=admin_role,
            access_code='500000',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        Employee.objects.filter(pk=self.current_dispatcher.pk).update(is_protected=True)
        self.current_dispatcher.refresh_from_db()
        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session['device_kind'] = 'personal'
        session.save()

        response = self.client.get(reverse('dispatcher_control'))
        self.assertContains(response, 'data-confirm="Начать смену горного диспетчера?"')
        self.assertNotContains(response, 'data-shared-shift-login-open')

        start_response = self.client.post(
            reverse('dispatcher_toggle_shift'),
            {'shift_action': 'start'},
        )
        self.assertEqual(start_response.status_code, 302)
        shift = EmployeeShift.objects.get(
            employee=self.current_dispatcher,
            closed_at__isnull=True,
        )
        self.assertEqual(shift.workplace_code, 'dispatcher')
        self.assertEqual(shift.opened_by, self.current_dispatcher)

    def test_personal_dispatcher_gets_clear_error_for_another_open_role_shift(self):
        session = self.client.session
        session['device_kind'] = 'personal'
        session.save()
        EmployeeShift.objects.create(
            employee=self.current_dispatcher,
            shift_type='day',
            workplace_code='mining_master',
            opened_at=timezone.now(),
            opened_by=self.current_dispatcher,
        )

        response = self.client.post(
            reverse('dispatcher_toggle_shift'),
            {'shift_action': 'start'},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Подтвердите её завершение, чтобы начать смену Горного диспетчера.')
        self.assertFalse(
            EmployeeShift.objects.filter(
                employee=self.current_dispatcher,
                workplace_code='dispatcher',
                closed_at__isnull=True,
            ).exists()
        )

    def test_dispatcher_truck_actions_use_local_dom_update_hook(self):
        response = self.client.get(reverse('dispatcher_control'))
        dispatcher_static = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'js'
        )
        dispatcher_script = '\n'.join(
            (dispatcher_static / name).read_text(encoding='utf-8')
            for name in (
                'dispatcher-transport-v1.js',
                'dispatcher-detail-settings-v1.js',
                'dispatcher-detail-charts-v1.js',
                'dispatcher-detail-v1.js',
                'dispatcher-equipment-card-trigger-v1.js',
                'dispatcher-equipment-search-v1.js',
                'dispatcher-board-layout-v1.js',
                'dispatcher-complex-truck-racks-v1.js',
                'dispatcher-board-dnd-v1.js',
                'dispatcher-board-mutations-v1.js',
                'dispatcher-board-actions-v1.js',
                'dispatcher-board-v1.js',
                'dispatcher-fragment-reconciler-v1.js',
                'dispatcher-realtime-v1.js',
                'dispatcher-control-v1.js',
            )
        )

        self.assertContains(response, 'js/dispatcher-control-v1.js')
        self.assertContains(response, 'js/dispatcher-transport-v1.js')
        self.assertContains(response, 'js/dispatcher-detail-settings-v1.js')
        self.assertContains(response, 'js/dispatcher-detail-charts-v1.js')
        self.assertContains(response, 'js/dispatcher-detail-v1.js')
        self.assertContains(response, 'js/dispatcher-equipment-card-trigger-v1.js')
        self.assertContains(response, 'js/dispatcher-equipment-search-v1.js')
        self.assertContains(response, 'js/dispatcher-board-layout-v1.js')
        self.assertContains(response, 'js/dispatcher-complex-truck-racks-v1.js')
        self.assertContains(response, 'js/dispatcher-board-dnd-v1.js')
        self.assertContains(response, 'js/dispatcher-board-mutations-v1.js')
        self.assertContains(response, 'js/dispatcher-board-actions-v1.js')
        self.assertContains(response, 'js/dispatcher-board-v1.js')
        self.assertContains(response, 'js/dispatcher-fragment-reconciler-v1.js')
        self.assertContains(response, 'js/dispatcher-realtime-v1.js')
        self.assertContains(response, 'js/dispatcher-sounds-v1.js')
        self.assertContains(response, 'data-dispatcher-sound-toggle')
        self.assertContains(response, 'data-push-invite')
        self.assertContains(response, 'Включите системные уведомления')
        for marker in (
            'function applyDesktopTruckAction',
            'function sortEquipmentList',
            'function compareDesktopEquipmentTiles',
            'function removeDuplicateDesktopTruckTiles',
            'function reconcileTruckUniqueness',
            'function refreshDesktopBoardIntegrity',
            'function refreshDesktopBoardAfterStructuralAction',
            'moveDesktopTruckToComplex',
            'releaseDesktopComplexTrucks',
            'activateDesktopComplexFromExcavatorTile',
            'moveDesktopComplexToExcavatorGarage',
            'function applyDispatcherOperationalStateRefresh',
            'function refreshDispatcherDesktopBoardFromServer',
            'bindDispatcherDesktopInteractions',
            'hostWindow.initAppConfirmForms',
            'hostWindow.initDispatcherThemeControls',
            'hostWindow.initDispatcherRadialClocks',
            'eventsTruncated',
            'function hasDispatcherRelevantEvents',
            'return Array.isArray(events) && events.length > 0;',
            'incomingRefreshQueueGraceMs',
            'DISPATCHER_SYNC_REQUEST_TIMEOUT_MS = 12000',
            'window.DispatcherSyncDebug',
            'isDispatcherSyncQueueBlockingRefresh',
            'type: "assign"',
            'type: "release"',
            'type: "release_complex"',
        ):
            self.assertIn(marker, dispatcher_script)
        self.assertNotIn('canTrustLocalDispatcherAssignmentEvents', dispatcher_script)
        self.assertNotIn('localAssignmentAppliedUntil', dispatcher_script)

    def test_dispatcher_reports_and_linked_pages_have_no_manual_refresh_prompt(self):
        for route in (
            'dispatcher_reports', 'dispatcher_shift_log', 'dispatcher_mining_volumes',
            'dispatcher_downtimes', 'dispatcher_transport', 'dispatcher_management',
            'dispatcher_shift_trucks', 'dispatcher_shift_excavation',
            'dispatcher_shift_hourly', 'dispatcher_shift_hourly_grid', 'dispatcher_shift_hourly_max',
            'dispatcher_unloading_wait',
            'customer_daily_report', 'volume_report', 'downtime_report', 'report_template_builder',
        ):
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertContains(response, 'configureDispatcherRealtime')
                self.assertContains(response, 'data-connection-indicator')
                self.assertNotContains(response, 'data-app-realtime-update')
                self.assertNotContains(response, 'На сервере появились новые данные.')

    def test_dispatcher_screen_has_own_pwa_and_sync_overlay(self):
        response = self.client.get(reverse('dispatcher_control'))
        dispatcher_script_path = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'js'
            / 'dispatcher-control-v1.js'
        )
        dispatcher_script = dispatcher_script_path.read_text(encoding='utf-8')

        self.assertContains(response, reverse('dispatcher_manifest'))
        self.assertContains(response, 'rel="manifest"')
        self.assertContains(response, '/dispatcher-sw.js')
        self.assertContains(response, 'dispatcher-desktop-shell-v171')
        for stylesheet in (
            'dispatcher-control-v1.css',
            'dispatcher-workspace-v1.css',
            'dispatcher-detail-v1.css',
            'dispatcher-adaptive-v1.css',
            'dispatcher-detail-overrides-v1.css',
            'dispatcher-canvas-v1.css',
        ):
            self.assertContains(
                response,
                f'css/{stylesheet}?v=dispatcher-desktop-shell-v171',
            )
        self.assertIn('dispatcherServiceWorkerScope || "/dispatcher/"', dispatcher_script)
        self.assertContains(
            response,
            'js/dispatcher-canvas-v1.js?v=dispatcher-desktop-shell-v171',
        )
        self.assertContains(
            response,
            'js/dispatcher-haul-assignment-state-v1.js?v=dispatcher-desktop-shell-v171',
        )
        self.assertContains(
            response,
            'js/dispatcher-equipment-card-trigger-v1.js?v=dispatcher-desktop-shell-v171',
        )
        self.assertContains(
            response,
            'js/dispatcher-board-layout-v1.js?v=dispatcher-desktop-shell-v171',
        )
        self.assertContains(
            response,
            'js/dispatcher-board-dnd-v1.js?v=dispatcher-desktop-shell-v171',
        )
        self.assertContains(
            response,
            'js/dispatcher-board-mutations-v1.js?v=dispatcher-desktop-shell-v171',
        )
        self.assertContains(
            response,
            'js/dispatcher-board-actions-v1.js?v=dispatcher-desktop-shell-v171',
        )
        self.assertIn('registration.update()', dispatcher_script)
        self.assertIn('SKIP_WAITING', dispatcher_script)
        self.assertContains(response, 'data-app-sync-overlay')
        self.assertIn('showAppSyncOverlay', dispatcher_script)
        self.assertContains(response, 'data-app-realtime-status')
        self.assertNotContains(response, 'data-app-realtime-update')
        self.assertNotContains(response, 'На сервере появились новые данные.')
        self.assertContains(response, 'data-realtime-screen')
        self.assertContains(response, 'data-operational-state-version')
        self.assertContains(response, 'window.AppRealtimeConfig')
        self.assertContains(response, 'initialVersion: Number(document.body.dataset.operationalStateVersion || 0)')
        self.assertContains(response, 'js/realtime-client.js')
        self.assertContains(response, 'workPollIntervalMs: 5000')
        self.assertContains(response, 'observerPollIntervalMs: 15000')
        self.assertContains(response, 'dispatcher-control')
        self.assertContains(response, '{name: "dispatcher-reports", role: "dispatcher", mode: "connection"')
        self.assertNotContains(response, 'role: "dispatcher", mode: "manual"')
        self.assertContains(response, 'system-admin')
        self.assertContains(response, '{name: "management-shift-analytics", role: "management", mode: "custom"')
        self.assertContains(response, '{name: "management-reports", role: "management", mode: "manual"')
        self.assertNotContains(response, 'mechanic-downtimes')
        self.assertContains(response, '{name: "excavator", role: "excavator_operator", mode: "custom"')
        self.assertContains(response, '{name: "driver", role: "driver", mode: "custom"')
        self.assertIn('is-realtime-stale', dispatcher_script)
        self.assertContains(response, 'Проверяем связь…')
        self.assertContains(response, 'data-connection-indicator')
        self.assertNotContains(response, '/mining-master-sw.js')

        realtime_client = Path(__file__).resolve().parents[1] / 'static' / 'js' / 'realtime-client.js'
        script = realtime_client.read_text(encoding='utf-8')
        self.assertIn('operational-state-connection', script)
        self.assertIn('window.addEventListener("focus"', script)
        self.assertIn('window.addEventListener("pageshow"', script)
        self.assertIn('window.addEventListener("online"', script)
        self.assertIn('window.addEventListener("offline"', script)
        self.assertIn('window.applyOperationalStateRefresh', script)
        self.assertIn('window.AppRealtime', script)
        self.assertIn('getDebugState', script)
        self.assertIn('initialVersion', script)
        self.assertIn('previousVersion', script)
        self.assertIn('buildOperationalStatePollUrl', script)
        self.assertIn('url.searchParams.set("include_events", connectionOnly ? "0" : "1")', script)
        self.assertIn('operational-state-refresh-deferred', script)
        self.assertIn('pending_mobile_queue', script)
        self.assertNotIn('refreshMobileBoardFromServer', dispatcher_script)
        self.assertNotIn('bindMiningMasterMobileScreens', dispatcher_script)
        self.assertNotIn('delayMs : 5000', response.content.decode('utf-8'))
        self.assertIn('operational-state-update-available', script)
        self.assertIn('has-realtime-update', script)
        self.assertIn('refreshManualRealtimeScreen', script)

    def test_dispatcher_manifest_is_installable_pwa_manifest(self):
        response = self.client.get(reverse('dispatcher_manifest'))
        manifest = json.loads(response.content.decode('utf-8'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/manifest+json; charset=utf-8')
        self.assertEqual(manifest['name'], 'Горный диспетчер')
        self.assertEqual(manifest['start_url'], reverse('dispatcher_control'))
        self.assertEqual(manifest['scope'], '/dispatcher/')
        self.assertEqual(manifest['display'], 'standalone')
        self.assertEqual(manifest['orientation'], 'landscape')
        self.assertIn('icons', manifest)
        self.assertTrue(any(icon.get('sizes') == '192x192' for icon in manifest['icons']))
        self.assertTrue(any(icon.get('sizes') == '512x512' for icon in manifest['icons']))
        self.assertTrue(any(icon.get('purpose') == 'maskable' for icon in manifest['icons']))

    def test_dispatcher_service_worker_serves_installable_shell(self):
        response = self.client.get(reverse('dispatcher_service_worker'))
        script = response.content.decode('utf-8')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/javascript; charset=utf-8')
        self.assertEqual(response['Service-Worker-Allowed'], '/dispatcher/')
        # Версия оболочки поднимается при каждой заметной правке пульта, и
        # зашитая строка роняла проверку на ровном месте. Сверяем с каталогом
        # приложений: важно, что скрипт отдаёт объявленную версию.
        self.assertIn(ROLE_APPS_BY_CODE['dispatcher'].shell_version, script)
        self.assertIn(reverse('dispatcher_control'), script)
        self.assertIn(reverse('dispatcher_manifest'), script)
        self.assertIn('/static/js/realtime-client.js', script)
        self.assertIn('/static/js/role-readonly.js', script)
        self.assertNotIn('ignoreSearch: true', script)
        self.assertIn('networkFirstStatic(request)', script)
        self.assertIn('request.headers.get("X-Requested-With") === "XMLHttpRequest"', script)
        self.assertIn('networkOnly(request)', script)
        self.assertIn('self.addEventListener("fetch"', script)
        self.assertIn('SKIP_WAITING', script)
        self.assertIn('GET_VERSION', script)

    def test_dispatcher_pwa_routes_are_served_by_isolated_module(self):
        self.assertEqual(
            resolve(reverse('dispatcher_manifest')).func.__module__,
            'trips.dispatcher_pwa',
        )
        self.assertEqual(
            resolve(reverse('dispatcher_service_worker')).func.__module__,
            'trips.dispatcher_pwa',
        )

    def test_shared_desktop_blocks_direct_start_without_reauth(self):
        response = self.client.post(reverse('dispatcher_toggle_shift'), {'shift_action': 'start'})

        self.assertRedirects(response, reverse('dispatcher_control'))
        self.assertFalse(
            EmployeeShift.objects
            .filter(employee=self.current_dispatcher, closed_at__isnull=True)
            .exists()
        )

    def test_blocked_dispatcher_can_service_close_previous_shift_with_reason(self):
        previous_dispatcher = Employee.objects.create(
            full_name='Предыдущий диспетчер',
            phone='79000000501',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=previous_dispatcher,
            role=self.dispatcher_role,
            access_code='500001',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        blocking_shift = EmployeeShift.objects.create(
            employee=previous_dispatcher,
            shift_type='day',
            opened_at=timezone.now() - timedelta(hours=13),
            opened_by=previous_dispatcher,
        )

        page = self.client.get(reverse('dispatcher_control'))

        self.assertContains(page, 'Предыдущий диспетчер')
        self.assertContains(page, 'Закрыть предыдущую смену служебно')
        response = self.client.post(
            reverse('dispatcher_service_close_shift', args=[blocking_shift.id]),
            {'reason': 'Предыдущий сотрудник не завершил смену'},
        )
        blocking_shift.refresh_from_db()

        self.assertRedirects(response, reverse('dispatcher_control'))
        self.assertIsNotNone(blocking_shift.closed_at)
        self.assertTrue(blocking_shift.is_service_closed)
        self.assertEqual(blocking_shift.closed_by, self.current_dispatcher)
        action = DispatcherActionLog.objects.get(
            action_type=DispatcherActionType.SERVICE_CLOSE_SHIFT,
            shift=blocking_shift,
        )
        self.assertEqual(action.reason, 'Предыдущий сотрудник не завершил смену')

    def test_service_close_requires_reason_and_rejects_own_shift(self):
        own_shift = EmployeeShift.objects.create(
            employee=self.current_dispatcher,
            shift_type='day',
            opened_at=timezone.now(),
            opened_by=self.current_dispatcher,
        )

        missing_reason_response = self.client.post(
            reverse('dispatcher_service_close_shift', args=[own_shift.id]),
            {'reason': ''},
        )
        own_shift.refresh_from_db()
        self.assertRedirects(missing_reason_response, reverse('dispatcher_control'))
        self.assertIsNone(own_shift.closed_at)

        own_shift_response = self.client.post(
            reverse('dispatcher_service_close_shift', args=[own_shift.id]),
            {'reason': 'Попытка закрыть свою смену'},
        )
        own_shift.refresh_from_db()
        self.assertRedirects(own_shift_response, reverse('dispatcher_control'))
        self.assertIsNone(own_shift.closed_at)

    def test_open_dispatcher_shift_reloads_access_employee_and_rejects_dismissed_stale_object(self):
        self.assertTrue(self.current_access.employee.is_active)
        Employee.objects.filter(pk=self.current_dispatcher.pk).update(
            status=Employee.Status.DISMISSED,
            is_active=False,
        )

        with self.assertRaisesMessage(ValidationError, 'Сотрудник неактивен или уволен'):
            open_dispatcher_shift(self.current_access)

        self.assertFalse(
            EmployeeShift.objects.filter(employee_id=self.current_dispatcher.pk).exists()
        )

    def test_shared_desktop_can_start_shift_with_dispatcher_credentials(self):
        next_dispatcher = Employee.objects.create(
            full_name='Сменный диспетчер',
            phone='79000000544',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        next_access = EmployeeAccess.objects.create(
            employee=next_dispatcher,
            role=self.dispatcher_role,
            access_code='544544',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )

        response = self.client.post(
            reverse('dispatcher_toggle_shift'),
            {
                'shift_action': 'start',
                'reauth_phone': '900-000-05-44',
                'reauth_access_code': '54-45-44',
                'device_kind': 'shared',
            },
        )

        self.assertRedirects(response, reverse('dispatcher_control'))
        self.assertFalse(
            EmployeeShift.objects
            .filter(employee=self.current_dispatcher, closed_at__isnull=True)
            .exists()
        )
        self.assertTrue(
            EmployeeShift.objects
            .filter(employee=next_dispatcher, closed_at__isnull=True)
            .exists()
        )
        self.assertEqual(self.client.session['employee_access_id'], next_access.id)
        self.assertEqual(self.client.session['device_kind'], 'shared')


class DispatcherGarageCurrentStateTests(TestCase):
    FIXED_DAY_SHIFT_OPENED_AT = datetime(
        2026,
        9,
        21,
        10,
        0,
        tzinfo=ZoneInfo('Asia/Vladivostok'),
    )

    def setUp(self):
        self.dispatcher = Employee.objects.create(full_name='Диспетчер смены')
        self.shift = EmployeeShift.objects.create(
            employee=self.dispatcher,
            shift_type='day',
            opened_at=timezone.now() - timedelta(hours=1),
        )
        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.excavator = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='1')
        self.idle_excavator = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='2')
        self.free_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='10')
        self.active_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='11')
        self.downtime_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='12')
        self.assigned_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='13')
        self.rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        self.dump_point = DumpPoint.objects.create(name='ККД')
        self.reason = DowntimeReason.objects.create(
            name='Аварийный простой',
            equipment_type=self.truck_type,
            is_critical=True,
        )

    def test_equipment_card_shows_first_watch_from_the_drivers_shift(self):
        driver = Employee.objects.create(
            full_name='Новый Водитель', hired_at=timezone.localdate() - timedelta(days=3),
        )
        EmployeeShift.objects.create(
            employee=driver, equipment=self.active_truck, shift_type='day',
            opened_at=timezone.now() - timedelta(minutes=10),
        )
        key = str(self.active_truck.pk)
        card = self.build_dashboard(equipment_card_ids=[key])['equipment_cards'][key]
        self.assertEqual(card['employee']['newcomer'], 'Первая вахта')

    def build_dashboard(self, *, reporting_period=None, equipment_card_ids=None, active_trips=None):
        if active_trips is None:
            active_trips = Trip.objects.filter(status__in=(TripStatus.ACTIVE, TripStatus.LOADED_WAITING_UNLOAD))
        return build_dispatcher_dashboard_context(
            dispatcher_shift=self.shift,
            active_trips=active_trips,
            pending_assignments=HaulAssignment.objects.filter(status=AssignmentStatus.PENDING),
            accepted_assignments=HaulAssignment.objects.filter(status=AssignmentStatus.ACCEPTED),
            recent_completed_trips=Trip.objects.none(),
            open_shifts=EmployeeShift.objects.filter(closed_at__isnull=True).exclude(id=self.shift.id),
            open_mechanic_downtimes=DowntimeEvent.objects.filter(ended_at__isnull=True),
            trucks=Equipment.objects.filter(equipment_type=self.truck_type).order_by('garage_number'),
            excavators=Equipment.objects.filter(equipment_type=self.excavator_type).order_by('garage_number'),
            recent_dispatcher_actions=[],
            reporting_period=reporting_period,
            equipment_card_ids=equipment_card_ids,
        )

    def test_k5_board_uses_selected_rock_even_after_trips_with_old_rock(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        self.shift.save(update_fields=['opened_at'])
        completed_at = self.shift.opened_at + timedelta(minutes=30)
        self.excavator.garage_number = '5'
        self.excavator.save(update_fields=['garage_number'])
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=self.rock,
            loading_horizon='135',
            loading_block='253',
        )
        HaulAssignment.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
            assigned_by=self.dispatcher,
        )
        loose_rock = RockType.objects.create(name='Рыхлая порода')
        self.idle_excavator.garage_number = '8'
        self.idle_excavator.save(update_fields=['garage_number'])
        other_rock = RockType.objects.create(name='Первичная сульфидная руда')
        ExcavatorPlacement.objects.create(
            excavator=self.idle_excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=other_rock,
            loading_horizon='60',
            loading_block='215',
        )
        trip = Trip.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            rock_type=loose_rock,
            dump_point=self.dump_point,
            status=TripStatus.COMPLETED,
            completed_at=completed_at,
            volume_m3=50,
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=completed_at - timedelta(minutes=10))

        board = self.build_dashboard()
        k5 = next(card for card in board['complex_zones'] if card['id'] == 'K-5')
        self.assertIn(str(loose_rock), [row['rock'] for row in k5['truck_rows']])
        self.assertEqual(k5['current_rock'], str(self.rock))
        k8 = next(card for card in board['complex_zones'] if card['id'] == 'K-8')
        self.assertEqual(k8['current_rock'], str(other_rock))
        self.assertEqual((k5['current_horizon'], k5['current_block']), ('Гор. 135', 'Блок 253'))
        self.assertEqual((k8['current_horizon'], k8['current_block']), ('Гор. 60', 'Блок 215'))
        trip.refresh_from_db()
        self.assertEqual(trip.rock_type, loose_rock)

    def test_k5_night_repair_recalculates_only_wrong_rock_in_scope(self):
        from deploy.data_updates.repair_k5_night_20261201 import repair

        self.excavator.garage_number = '5'
        self.excavator.save(update_fields=['garage_number'])
        loose = RockType.objects.create(name='Рыхлая порода')
        model = EquipmentModel.objects.create(name='Тест', equipment_type=self.truck_type)
        self.assigned_truck.model = model
        self.assigned_truck.save(update_fields=['model'])
        TruckCapacityRule.objects.create(equipment_model=model, rock_type=self.rock, volume_m3=40)
        load = datetime(2026, 12, 1, 21, tzinfo=ZoneInfo('Asia/Vladivostok'))

        def make_trip(excavator, loaded_at):
            return Trip.objects.create(
                truck=self.assigned_truck, excavator=excavator,
                rock_type=loose, dump_point=self.dump_point,
                status=TripStatus.COMPLETED, loaded_at=loaded_at,
                volume_m3=50, tonnage=97,
            )

        affected = make_trip(self.excavator, load)
        foreign = make_trip(self.idle_excavator, load)
        after_shift = make_trip(self.excavator, load + timedelta(hours=10))
        self.assertEqual(repair(apply=False)['matched'], 1)
        affected.refresh_from_db()
        self.assertEqual(affected.rock_type, loose)
        self.assertEqual(repair(apply=True)['matched'], 1)
        affected.refresh_from_db()
        self.assertEqual(affected.rock_type, self.rock)
        self.assertEqual(affected.volume_m3, Decimal('40'))
        self.assertEqual(affected.tonnage, Decimal('104'))
        for trip in (foreign, after_shift):
            trip.refresh_from_db()
            self.assertEqual(trip.rock_type, loose)
        self.assertEqual(repair(apply=True)['matched'], 0)

    def create_plan_group(self, *, equipment, mode, value, name='Группа плана', is_active=True):
        group = EquipmentPlanGroup.objects.create(
            name=name,
            code=f'group-{equipment.id}-{EquipmentPlanGroup.objects.count() + 1}',
            calculation_mode=mode,
            plan_value=value,
            is_active=is_active,
            active_from=production_work_date(self.shift.opened_at),
        )
        group.equipment.add(equipment)
        return group

    def open_equipment_shift(self, equipment, *, employee_name='Сотрудник'):
        employee = Employee.objects.create(full_name=employee_name)
        shift = EmployeeShift.objects.create(
            employee=employee,
            shift_type='day',
            equipment=equipment,
            opened_at=self.shift.opened_at,
            opened_by=employee,
        )
        assign_shift_plan_snapshot(shift)
        return shift

    def create_completed_trip(self, *, truck, excavator, unloading_shift=None, loading_shift=None, volume='850.00'):
        return Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            loading_shift=loading_shift,
            unloading_shift=unloading_shift,
            volume_m3=volume,
            status=TripStatus.COMPLETED,
            created_at=self.shift.opened_at + timedelta(minutes=5),
            completed_at=self.shift.opened_at + timedelta(minutes=10),
        )

    def test_garages_show_current_equipment_state(self):
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.active_truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.ACTIVE,
            created_at=timezone.now(),
        )
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        DowntimeEvent.objects.create(
            equipment=self.downtime_truck,
            reason=self.reason,
            started_at=timezone.now() - timedelta(minutes=15),
        )
        HaulAssignment.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )

        dashboard = self.build_dashboard()
        trucks_by_name = {tile['name']: tile for tile in dashboard['truck_garage_tiles']}
        complex_by_id = {card['id']: card for card in dashboard['complex_cards']}
        excavators_by_number = {
            tile['display_name']: tile
            for tile in dashboard['excavator_garage_tiles']
            if not tile.get('is_placeholder')
        }

        self.assertEqual(trucks_by_name['10']['status'], 'gray')
        self.assertEqual(trucks_by_name['10']['equipment_state_code'], 'free')
        self.assertEqual(trucks_by_name['10']['label'], 'Свободен')
        self.assertEqual(trucks_by_name['10']['percent'], 0)
        self.assertEqual(trucks_by_name['11']['status'], 'green')
        self.assertEqual(trucks_by_name['11']['equipment_state_code'], 'loaded_waiting_unload')
        self.assertEqual(trucks_by_name['11']['label'], 'На разгрузку')
        self.assertEqual(trucks_by_name['12']['status'], 'red')
        self.assertEqual(trucks_by_name['12']['equipment_state_code'], 'breakdown')
        self.assertEqual(trucks_by_name['12']['label'], 'Аварийный простой')
        assigned_tile = next(tile for tile in complex_by_id['K-1']['active_truck_tiles'] if tile['name'] == '13')
        self.assertEqual(assigned_tile['status'], 'blue')
        self.assertEqual(assigned_tile['equipment_state_code'], 'assigned')
        self.assertEqual(assigned_tile['label'], 'Назначена')
        self.assertEqual(excavators_by_number['2']['status'], 'gray')
        self.assertEqual(excavators_by_number['2']['equipment_state_code'], 'garage')
        self.assertEqual(excavators_by_number['2']['label'], 'Гараж')
        self.assertEqual(dashboard['equipment_state_ui']['free']['color_group'], 'gray')
        self.assertEqual(dashboard['equipment_state_ui']['garage']['color_group'], 'gray')

    def test_pending_release_stays_in_truck_garage_after_realtime_refresh(self):
        HaulAssignment.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            assigned_by=self.dispatcher,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now() - timedelta(minutes=10),
        )
        HaulAssignment.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            assigned_by=self.dispatcher,
            action=HaulAssignmentAction.RELEASE,
            status=AssignmentStatus.PENDING,
            effective_at=timezone.now() + timedelta(minutes=5),
        )

        dashboard = self.build_dashboard()

        garage_names = {str(tile['name']) for tile in dashboard['truck_garage_tiles']}
        complex_names = {
            str(tile['name'])
            for card in dashboard['complex_cards']
            for tile in card['active_truck_tiles']
        }
        self.assertIn('13', garage_names)
        self.assertNotIn('13', complex_names)

    def test_carryover_trip_is_visible_but_not_counted_in_new_shift_kpi(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        old_operator = Employee.objects.create(full_name='Машинист старой смены')
        old_loading_shift = EmployeeShift.objects.create(
            employee=old_operator,
            shift_type='night',
            equipment=self.excavator,
            opened_at=self.shift.opened_at - timedelta(hours=8),
            closed_at=self.shift.opened_at,
        )
        driver_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='Водитель переходящего рейса'),
            shift_type='day', equipment=self.active_truck, opened_at=self.shift.opened_at,
        )
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.active_truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            volume_m3='47.00',
            tonnage='127.37',
            status=TripStatus.LOADED_WAITING_UNLOAD,
            driver_control_shift=driver_shift,
            loading_shift=old_loading_shift,
        )
        Trip.objects.filter(pk=trip.pk).update(
            created_at=self.shift.opened_at - timedelta(minutes=10),
        )

        dashboard = self.build_dashboard()
        trucks_by_name = {tile['name']: tile for tile in dashboard['truck_garage_tiles']}

        self.assertEqual(trucks_by_name['11']['equipment_state_code'], 'loaded_waiting_unload')
        self.assertEqual(trucks_by_name['11']['label'], 'На разгрузку')
        self.assertEqual(dashboard['dispatcher_kpis']['fact_tons'], '0')

        Trip.objects.filter(pk=trip.pk).update(
            status=TripStatus.COMPLETED,
            completed_at=self.shift.opened_at + timedelta(minutes=10),
        )
        completed_dashboard = self.build_dashboard()

        self.assertEqual(completed_dashboard['dispatcher_kpis']['fact_tons'], '0')
        self.assertTrue(
            Trip.objects.filter(
                pk=trip.pk,
                loading_shift=old_loading_shift,
                status=TripStatus.COMPLETED,
            ).exists()
        )

    def test_trip_loaded_after_boundary_counts_for_actual_loading_shift(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        new_operator = Employee.objects.create(full_name='Машинист новой смены')
        new_loading_shift = EmployeeShift.objects.create(
            employee=new_operator,
            shift_type='day',
            equipment=self.excavator,
            opened_at=self.shift.opened_at + timedelta(minutes=1),
        )
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.active_truck,
            rock_type=self.rock,
            dump_point=self.dump_point,
            volume_m3='47.00',
            tonnage='127.37',
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loading_shift=new_loading_shift,
        )
        Trip.objects.filter(pk=trip.pk).update(
            created_at=self.shift.opened_at - timedelta(minutes=10),
        )

        dashboard = self.build_dashboard()

        self.assertEqual(dashboard['dispatcher_kpis']['fact_tons'], '127')
        filtered = self.build_dashboard(active_trips=Trip.objects.none())
        self.assertEqual(filtered['dispatcher_kpis']['fact_tons'], '0')

    def test_completed_load_contributes_to_dispatcher_period_of_its_operator_shift(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        operator = Employee.objects.create(full_name='Машинист завершённого рейса')
        operator_shift = EmployeeShift.objects.create(
            employee=operator, equipment=self.excavator, shift_type='day',
            opened_at=self.shift.opened_at + timedelta(minutes=1),
        )
        Trip.objects.create(
            excavator=self.excavator, truck=self.active_truck, loading_shift=operator_shift,
            rock_type=self.rock, dump_point=self.dump_point,
            status=TripStatus.COMPLETED, tonnage='127.37', volume_m3='47.00',
            loaded_at=self.shift.opened_at + timedelta(minutes=5),
            completed_at=self.shift.opened_at + timedelta(minutes=15),
        )
        self.assertEqual(self.build_dashboard()['dispatcher_kpis']['fact_tons'], '127')

    def test_night_shift_counts_completed_load_across_midnight_once(self):
        self.shift.shift_type = 'night'
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT.replace(hour=19)
        operator = Employee.objects.create(full_name='Машинист ночной смены')
        loading_shift = EmployeeShift.objects.create(
            employee=operator, equipment=self.excavator, shift_type='night',
            opened_at=self.shift.opened_at + timedelta(hours=5, minutes=10),
        )
        Trip.objects.create(
            excavator=self.excavator, truck=self.active_truck, loading_shift=loading_shift,
            rock_type=self.rock, dump_point=self.dump_point,
            status=TripStatus.COMPLETED, tonnage='127.37', volume_m3='47.00',
            loaded_at=self.shift.opened_at + timedelta(hours=6),
            completed_at=self.shift.opened_at + timedelta(hours=13),
        )
        self.assertEqual(self.build_dashboard()['dispatcher_kpis']['fact_tons'], '127')
        self.shift.shift_type = 'day'
        self.shift.opened_at += timedelta(hours=12)
        self.assertEqual(self.build_dashboard()['dispatcher_kpis']['fact_tons'], '0')

    def test_complex_cards_use_standard_equipment_state_colors(self):
        blue_excavator = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='3')
        yellow_excavator = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='4')
        orange_excavator = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='5')
        blue_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='14')
        yellow_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='15')
        repair_reason = DowntimeReason.objects.create(
            name='Ремонт механической службы',
            equipment_type=self.excavator_type,
            is_critical=False,
        )
        loading_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='Машинист текущей смены'),
            equipment=self.excavator,
            shift_type='day',
            opened_at=timezone.now() - timedelta(minutes=10),
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.active_truck,
            loading_shift=loading_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.ACTIVE,
            created_at=timezone.now(),
        )
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        HaulAssignment.objects.create(
            truck=blue_truck,
            excavator=blue_excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        HaulAssignment.objects.create(
            truck=yellow_truck,
            excavator=yellow_excavator,
            status=AssignmentStatus.PENDING,
        )
        ExcavatorPlacement.objects.create(
            excavator=orange_excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        DowntimeEvent.objects.create(
            equipment=orange_excavator,
            reason=repair_reason,
            started_at=timezone.now() - timedelta(minutes=15),
        )

        dashboard = self.build_dashboard()
        complex_by_id = {card['id']: card for card in dashboard['complex_cards']}

        self.assertEqual(complex_by_id['K-1']['status_key'], 'green')
        self.assertEqual(complex_by_id['K-1']['equipment_state_code'], 'working')
        self.assertEqual(complex_by_id['K-3']['status_key'], 'blue')
        self.assertEqual(complex_by_id['K-3']['equipment_state_code'], 'assigned')
        self.assertEqual(complex_by_id['K-4']['status_key'], 'yellow')
        self.assertEqual(complex_by_id['K-4']['equipment_state_code'], 'waiting')
        self.assertEqual(complex_by_id['K-5']['status_key'], 'orange')
        self.assertEqual(complex_by_id['K-5']['equipment_state_code'], 'repair')

    def test_complex_labels_and_realtime_keys_do_not_merge_plain_and_branded_number(self):
        plain_four = Equipment.objects.create(
            equipment_type=self.excavator_type,
            garage_number='4',
        )
        branded_four = Equipment.objects.create(
            equipment_type=self.excavator_type,
            garage_number='ТВИ 4',
        )
        ExcavatorPlacement.objects.create(
            excavator=plain_four,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        ExcavatorPlacement.objects.create(
            excavator=branded_four,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )

        dashboard = self.build_dashboard()
        cards = {
            card['equipment_card_id']: card
            for card in dashboard['complex_cards']
        }

        self.assertEqual(cards[str(plain_four.id)]['id'], 'K-4')
        self.assertEqual(cards[str(branded_four.id)]['id'], 'K-ТВИ-4')
        self.assertEqual(cards[str(plain_four.id)]['zone_key'], f'equipment-{plain_four.id}')
        self.assertEqual(cards[str(branded_four.id)]['zone_key'], f'equipment-{branded_four.id}')
        self.assertNotEqual(
            cards[str(plain_four.id)]['card_id'],
            cards[str(branded_four.id)]['card_id'],
        )
        zone_keys = [card['zone_key'] for card in dashboard['complex_zones']]
        self.assertEqual(len(zone_keys), len(set(zone_keys)))

    def test_every_active_complex_detail_uses_the_stable_equipment_key(self):
        dispatcher_role = Role.objects.create(code='dispatcher', name='Горный диспетчер')
        dispatcher_access = EmployeeAccess.objects.create(
            employee=self.dispatcher,
            role=dispatcher_role,
            access_code='515151',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        session = self.client.session
        session['employee_access_id'] = dispatcher_access.id
        session['device_kind'] = 'personal'
        session.save()

        plain_four = Equipment.objects.create(
            equipment_type=self.excavator_type,
            garage_number='4',
        )
        branded_four = Equipment.objects.create(
            equipment_type=self.excavator_type,
            garage_number='ТВИ 4',
        )
        active_excavators = (self.excavator, plain_four, branded_four)
        for excavator in active_excavators:
            ExcavatorPlacement.objects.create(
                excavator=excavator,
                zone=ExcavatorPlacement.Zone.ACTIVE,
            )

        for excavator in active_excavators:
            response = self.client.get(
                reverse(
                    'dispatcher_equipment_detail',
                    kwargs={
                        'category': 'complex',
                        'equipment_id': excavator.id,
                    },
                ),
                {'state_version': get_operational_state_version()},
                HTTP_ACCEPT='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )

            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(
                response.json()['card_key'],
                f'complex-equipment-{excavator.id}',
            )
            self.assertEqual(
                response.json()['card']['id'],
                f'complex-equipment-{excavator.id}',
            )

    def test_downtime_summaries_use_reason_state_color(self):
        upsert_default_equipment_states()
        waiting_state = EquipmentState.objects.get(code='waiting')
        waiting_reason = DowntimeReason.objects.create(
            name='Тестовое ожидание сводки',
            equipment_type=self.truck_type,
            equipment_state=waiting_state,
            is_critical=False,
        )
        DowntimeEvent.objects.create(
            equipment=self.downtime_truck,
            reason=waiting_reason,
            started_at=timezone.now(),
        )
        DowntimeEvent.objects.create(
            equipment=self.assigned_truck,
            reason=self.reason,
            started_at=timezone.now() - timedelta(minutes=15),
        )

        dashboard = self.build_dashboard()
        loss_by_label = {row['label']: row for row in dashboard['loss_reasons']}

        self.assertEqual(dashboard['event_rows'][0]['status'], 'warning')
        self.assertEqual(loss_by_label['Тестовое ожидание сводки']['status'], 'warning')
        self.assertEqual(loss_by_label['Аварийный простой']['status'], 'danger')

    def test_dispatcher_dashboard_returns_truck_snapshot_plan_progress(self):
        group = self.create_plan_group(
            equipment=self.free_truck,
            mode=PlanCalculationMode.TRIPS,
            value='3.00',
            name='Самосвалы БелАЗ dispatcher',
        )
        truck_shift = self.open_equipment_shift(self.free_truck, employee_name='Водитель БелАЗ')
        self.create_completed_trip(truck=self.free_truck, excavator=self.excavator, unloading_shift=truck_shift)

        group.plan_value = '10.00'
        group.save(update_fields=['plan_value'])
        dashboard = self.build_dashboard()
        trucks_by_name = {tile['name']: tile for tile in dashboard['truck_garage_tiles']}
        tile = trucks_by_name['10']

        self.assertEqual(tile['plan_status'], PlanAssignmentStatus.ASSIGNED)
        self.assertEqual(tile['plan_group_name'], 'Самосвалы БелАЗ dispatcher')
        self.assertEqual(tile['plan_calculation_mode'], PlanCalculationMode.TRIPS)
        self.assertEqual(tile['plan_value'], '3')
        self.assertEqual(tile['plan_fact_value'], '1')
        self.assertEqual(tile['plan_unit'], 'рейса')
        self.assertEqual(tile['percent'], 33)
        self.assertEqual(tile['plan']['percent'], 33)
        self.assertEqual(tile['plan']['fact_plan_label'], '1 / 3 рейса')
        self.assertEqual(tile['plan']['value'], truck_shift.plan_value)
        self.assertFalse(tile['plan_inactive_fill'])

    def test_truck_shift_detail_counts_only_its_completed_trips_and_actual_destinations(self):
        shift = self.open_equipment_shift(self.free_truck, employee_name='Водитель')
        completed = self.create_completed_trip(truck=self.free_truck, excavator=self.excavator, unloading_shift=shift)
        actual = DumpPoint.objects.create(name='Северный склад')
        Trip.objects.filter(pk=completed.pk).update(actual_dump_point=actual)
        self.create_completed_trip(truck=self.assigned_truck, excavator=self.excavator, unloading_shift=shift)
        Trip.objects.create(
            truck=self.free_truck, excavator=self.excavator, rock_type=self.rock, dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD, loaded_at=timezone.now(),
        )

        key = str(self.free_truck.pk)
        card = self.build_dashboard(equipment_card_ids=[key])['equipment_cards'][key]
        report = card['shift_report']['truck_shift']
        self.assertEqual(report['completed_count'], 1)
        self.assertEqual(report['destinations'], [{'label': str(actual), 'count': 1}])
        self.assertCountEqual([row['status_code'] for row in report['trips']], [
            TripStatus.LOADED_WAITING_UNLOAD, TripStatus.COMPLETED,
        ])

    def test_assigned_truck_without_open_shift_uses_current_group_plan_with_neutral_fill(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        self.shift.save(update_fields=['opened_at'])
        self.create_plan_group(
            equipment=self.assigned_truck,
            mode=PlanCalculationMode.TRIPS,
            value='4.00',
            name='Самосвалы без открытой смены',
        )
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        HaulAssignment.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        excavator_shift = self.open_equipment_shift(
            self.excavator,
            employee_name='Машинист экскаватора',
        )
        completed_trip = self.create_completed_trip(
            truck=self.assigned_truck,
            excavator=self.excavator,
            loading_shift=excavator_shift,
        )
        Trip.objects.filter(pk=completed_trip.pk).update(
            created_at=self.shift.opened_at + timedelta(minutes=5),
            completed_at=self.shift.opened_at + timedelta(minutes=10),
        )

        dashboard = self.build_dashboard()
        assigned_tile = next(
            tile
            for card in dashboard['complex_cards']
            for tile in card['active_truck_tiles']
            if tile['name'] == '13'
        )

        self.assertFalse(assigned_tile['has_current_shift'])
        self.assertEqual(assigned_tile['plan_status'], PlanAssignmentStatus.ASSIGNED)
        self.assertEqual(assigned_tile['plan_group_name'], 'Самосвалы без открытой смены')
        self.assertEqual(assigned_tile['plan_calculation_mode'], PlanCalculationMode.TRIPS)
        self.assertEqual(assigned_tile['plan_value'], '4')
        self.assertEqual(assigned_tile['plan_fact_value'], '1')
        self.assertEqual(assigned_tile['percent'], 25)
        self.assertTrue(assigned_tile['plan_inactive_fill'])

    def test_truck_without_open_shift_keeps_its_own_plan_when_reassigned(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        self.shift.save(update_fields=['opened_at'])
        truck_plan = self.create_plan_group(
            equipment=self.free_truck,
            mode=PlanCalculationMode.TRIPS,
            value='4.00',
            name='Сменный план самосвалов',
        )
        truck_plan.equipment.add(self.assigned_truck)
        self.create_plan_group(
            equipment=self.excavator,
            mode=PlanCalculationMode.VOLUME,
            value='5000.00',
            name='Сменный план экскаваторов',
        )
        for excavator in (self.excavator, self.idle_excavator):
            ExcavatorPlacement.objects.create(excavator=excavator, zone=ExcavatorPlacement.Zone.ACTIVE)
        for truck in (self.free_truck, self.assigned_truck):
            HaulAssignment.objects.create(truck=truck, excavator=self.excavator, status=AssignmentStatus.ACCEPTED)
        excavator_shift = self.open_equipment_shift(
            self.excavator,
            employee_name='Машинист первого экскаватора',
        )
        next_excavator_shift = self.open_equipment_shift(
            self.idle_excavator,
            employee_name='Машинист второго экскаватора',
        )
        loaded_at = self.shift.opened_at + timedelta(minutes=5)
        Trip.objects.create(
            truck=self.free_truck,
            excavator=self.excavator,
            loading_shift=excavator_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            volume_m3='50.00',
            loaded_at=loaded_at,
            status=TripStatus.UNCONTROLLED,
        )
        # Опоздавшая запись с разгрузкой в текущей смене всё равно
        # относится к предыдущей смене по времени погрузки.
        previous_trip = self.create_completed_trip(truck=self.free_truck, excavator=self.excavator)
        Trip.objects.filter(pk=previous_trip.pk).update(
            loaded_at=self.shift.opened_at.replace(hour=6, minute=59),
            created_at=loaded_at,
        )
        Trip.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            loading_shift=excavator_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            loaded_at=loaded_at,
            status=TripStatus.CANCELLED,
        )

        def complexes_by_excavator(dashboard):
            return {card['card_id']: card for card in dashboard['complex_cards']}

        def percentages_by_truck(card):
            return {tile['name']: tile['percent'] for tile in card['active_truck_tiles']}

        first_key = f'complex-equipment-{self.excavator.pk}'
        next_key = f'complex-equipment-{self.idle_excavator.pk}'
        complexes = complexes_by_excavator(self.build_dashboard())
        self.assertEqual(percentages_by_truck(complexes[first_key]), {'10': 25, '13': 0})
        self.assertEqual(complexes[first_key]['percent'], 1)

        HaulAssignment.objects.filter(truck=self.free_truck).update(status=AssignmentStatus.CANCELLED)
        HaulAssignment.objects.create(
            truck=self.free_truck,
            excavator=self.idle_excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        complexes = complexes_by_excavator(self.build_dashboard())
        self.assertEqual(percentages_by_truck(complexes[next_key]), {'10': 25})

        Trip.objects.create(
            truck=self.free_truck,
            excavator=self.idle_excavator,
            loading_shift=next_excavator_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            volume_m3='50.00',
            loaded_at=loaded_at + timedelta(minutes=30),
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )

        dashboard = self.build_dashboard()
        complexes = complexes_by_excavator(dashboard)
        self.assertEqual(percentages_by_truck(complexes[first_key]), {'13': 0})
        self.assertEqual(percentages_by_truck(complexes[next_key]), {'10': 50})
        self.assertEqual(complexes[first_key]['percent'], 1)
        self.assertFalse(complexes[next_key]['plan_has_plan'])
        assigned_tile = complexes[next_key]['active_truck_tiles'][0]
        self.assertFalse(assigned_tile['has_current_shift'])
        self.assertTrue(assigned_tile['plan_inactive_fill'])
        self.assertEqual(assigned_tile['plan_group_name'], truck_plan.name)
        self.assertEqual(dashboard['equipment_cards'][str(self.free_truck.pk)]['plan']['fact_plan_label'], '2 / 4 рейса')
        board_html = render_to_string(
            'trips/includes/dispatcher_board.html',
            {
                'dispatcher_dashboard': dashboard,
                'mining_master_mobile_enabled': False,
            },
        )
        for number, percent in (('10', 50), ('13', 0)):
            with self.subTest(truck=number):
                tile_tag = re.search(
                    r'<article class="dispatcher-truck-tile complex-truck-tile[^>]*'
                    rf'data-equipment-name="{number}"[^>]*>',
                    board_html,
                )
                self.assertIsNotNone(tile_tag)
                self.assertIn('is-inactive-plan-fill', tile_tag.group(0))
                self.assertIn(f'--tile-progress: {percent}%;', tile_tag.group(0))
                self.assertIn(f'data-plan-percent="{percent}"', tile_tag.group(0))

        # Смена мастера началась после первой погрузки. План самосвала
        # по-прежнему учитывает её в том же производственном периоде.
        with patch('trips.views.timezone.now', return_value=excavator_shift.opened_at + timedelta(hours=1)):
            tablet_dashboard = self.build_dashboard(reporting_period={
                'starts_at': loaded_at + timedelta(minutes=10),
            })
        tablet_complexes = complexes_by_excavator(tablet_dashboard)
        self.assertEqual(percentages_by_truck(tablet_complexes[first_key]), {'13': 0})
        self.assertEqual(percentages_by_truck(tablet_complexes[next_key]), {'10': 50})
        self.assertEqual(
            tablet_dashboard['equipment_cards'][str(self.free_truck.pk)]['plan']['progress_loop_percent'],
            50,
        )

    def test_assigned_truck_with_open_shift_keeps_its_own_snapshot_plan(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        self.shift.save(update_fields=['opened_at'])
        self.create_plan_group(
            equipment=self.assigned_truck,
            mode=PlanCalculationMode.TRIPS,
            value='4.00',
            name='Самосвалы тест личного snapshot',
        )
        self.create_plan_group(
            equipment=self.excavator,
            mode=PlanCalculationMode.VOLUME,
            value='5000.00',
            name='Экскаваторы тест приоритета snapshot',
        )
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        HaulAssignment.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        truck_shift = self.open_equipment_shift(
            self.assigned_truck,
            employee_name='Водитель самосвала',
        )
        excavator_shift = self.open_equipment_shift(
            self.excavator,
            employee_name='Машинист экскаватора',
        )
        self.create_completed_trip(
            truck=self.assigned_truck,
            excavator=self.excavator,
            unloading_shift=truck_shift,
            loading_shift=excavator_shift,
            volume='2652.00',
        )

        dashboard = self.build_dashboard()
        assigned_tile = next(
            tile
            for card in dashboard['complex_cards']
            for tile in card['active_truck_tiles']
            if tile['name'] == '13'
        )

        self.assertTrue(assigned_tile['has_current_shift'])
        self.assertEqual(assigned_tile['plan_group_name'], 'Самосвалы тест личного snapshot')
        self.assertEqual(assigned_tile['plan_calculation_mode'], PlanCalculationMode.TRIPS)
        self.assertEqual(assigned_tile['plan_value'], '4')
        self.assertEqual(assigned_tile['plan_fact_value'], '1')
        self.assertEqual(assigned_tile['percent'], 25)
        self.assertFalse(assigned_tile['plan_inactive_fill'])

    def test_master_truck_tile_and_card_use_the_whole_driver_shift(self):
        self.create_plan_group(equipment=self.assigned_truck, mode=PlanCalculationMode.TRIPS, value='4.00')
        ExcavatorPlacement.objects.create(excavator=self.excavator, zone=ExcavatorPlacement.Zone.ACTIVE)
        HaulAssignment.objects.create(
            truck=self.assigned_truck, excavator=self.excavator, status=AssignmentStatus.ACCEPTED,
        )
        driver_shift = self.open_equipment_shift(self.assigned_truck, employee_name='Водитель самосвала')
        master_started_at = driver_shift.opened_at + timedelta(minutes=20)
        for _ in range(2):
            self.create_completed_trip(truck=self.assigned_truck, excavator=self.excavator, unloading_shift=driver_shift)
        later_trip = self.create_completed_trip(
            truck=self.assigned_truck, excavator=self.excavator, unloading_shift=driver_shift,
        )
        Trip.objects.filter(pk=later_trip.pk).update(completed_at=master_started_at + timedelta(minutes=4))

        # A trip completed during the master's period without credit to this driver
        # shift belongs in the master's report, but contributes nothing to the tile.
        other_trip = self.create_completed_trip(truck=self.assigned_truck, excavator=self.excavator)
        Trip.objects.filter(pk=other_trip.pk).update(completed_at=master_started_at + timedelta(minutes=6))

        def assigned_tile(dashboard):
            return next(
                tile
                for complex_card in dashboard['complex_cards']
                for tile in complex_card['active_truck_tiles']
                if tile['name'] == self.assigned_truck.garage_number
            )

        dispatcher = self.build_dashboard()
        tablet = self.build_dashboard(reporting_period={'starts_at': master_started_at})
        for dashboard in (dispatcher, tablet):
            tile = assigned_tile(dashboard)
            plan = dashboard['equipment_cards'][str(self.assigned_truck.pk)]['plan']
            self.assertEqual(tile['plan_fact_value'], '3')
            self.assertEqual(tile['percent'], 75)
            self.assertEqual(tile['plan_visual']['loop_progress'], 75)
            self.assertEqual(plan['progress_percent'], 75)
            self.assertEqual(plan['progress_loop_percent'], 75)

    def test_inactive_truck_plan_uses_seven_to_seven_period_without_dispatcher_shift(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        self.shift.save(update_fields=['opened_at'])
        self.create_plan_group(
            equipment=self.assigned_truck,
            mode=PlanCalculationMode.TRIPS,
            value='4.00',
            name='Самосвалы без смены диспетчера',
        )
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        HaulAssignment.objects.create(
            truck=self.assigned_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        completed_trip = self.create_completed_trip(
            truck=self.assigned_truck,
            excavator=self.excavator,
        )
        Trip.objects.filter(pk=completed_trip.pk).update(
            created_at=self.FIXED_DAY_SHIFT_OPENED_AT + timedelta(minutes=5),
            completed_at=self.FIXED_DAY_SHIFT_OPENED_AT + timedelta(minutes=10),
        )
        yesterday_trip = self.create_completed_trip(truck=self.assigned_truck, excavator=self.excavator)
        Trip.objects.filter(pk=yesterday_trip.pk).update(loaded_at=self.FIXED_DAY_SHIFT_OPENED_AT - timedelta(days=1))
        cancelled_trip = self.create_completed_trip(truck=self.assigned_truck, excavator=self.excavator)
        Trip.objects.filter(pk=cancelled_trip.pk).update(status=TripStatus.CANCELLED, loaded_at=self.FIXED_DAY_SHIFT_OPENED_AT)

        with patch(
            'core.production_time.timezone.now',
            return_value=self.FIXED_DAY_SHIFT_OPENED_AT + timedelta(hours=1),
        ):
            dashboard = build_dispatcher_dashboard_context(
                dispatcher_shift=None,
                active_trips=Trip.objects.none(),
                pending_assignments=HaulAssignment.objects.filter(status=AssignmentStatus.PENDING),
                accepted_assignments=HaulAssignment.objects.filter(status=AssignmentStatus.ACCEPTED),
                recent_completed_trips=Trip.objects.none(),
                open_shifts=EmployeeShift.objects.none(),
                open_mechanic_downtimes=DowntimeEvent.objects.none(),
                trucks=Equipment.objects.filter(equipment_type=self.truck_type).order_by('garage_number'),
                excavators=Equipment.objects.filter(equipment_type=self.excavator_type).order_by('garage_number'),
                recent_dispatcher_actions=[],
            )

        assigned_tile = next(
            tile
            for card in dashboard['complex_cards']
            for tile in card['active_truck_tiles']
            if tile['name'] == '13'
        )
        self.assertFalse(assigned_tile['has_current_shift'])
        self.assertEqual(assigned_tile['plan_group_name'], 'Самосвалы без смены диспетчера')
        self.assertEqual(assigned_tile['plan_fact_value'], '1')
        self.assertEqual(assigned_tile['percent'], 25)
        self.assertTrue(assigned_tile['plan_inactive_fill'])
        card = dashboard['equipment_cards'][str(self.assigned_truck.pk)]
        metrics = {row['label']: row['value'] for row in card['shift_report']['metrics']}
        self.assertEqual(metrics['Рейсы'], '1')
        self.assertEqual(metrics['Завершены'], '1')

    def test_dispatcher_dashboard_returns_excavator_snapshot_plan_progress(self):
        self.create_plan_group(
            equipment=self.excavator,
            mode=PlanCalculationMode.VOLUME,
            value='3000.00',
            name='Экскаваторы 4000 dispatcher',
        )
        excavator_shift = self.open_equipment_shift(self.excavator, employee_name='Машинист 4000')
        self.create_completed_trip(truck=self.free_truck, excavator=self.excavator, loading_shift=excavator_shift, volume='850.00')
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )

        dashboard = self.build_dashboard()
        complex_by_id = {card['id']: card for card in dashboard['complex_cards']}
        card = complex_by_id['K-1']

        self.assertEqual(card['plan_status'], PlanAssignmentStatus.ASSIGNED)
        self.assertEqual(card['plan_group_name'], 'Экскаваторы 4000 dispatcher')
        self.assertEqual(card['plan_calculation_mode'], PlanCalculationMode.VOLUME)
        self.assertEqual(card['plan_value'], '3 000')
        self.assertEqual(card['plan_fact_value'], '850')
        self.assertEqual(card['plan_unit'], 'м³')
        self.assertEqual(card['percent'], 28)
        self.assertEqual(card['plan']['fact_plan_label'], '850 / 3 000 м³')

    def test_complex_shift_output_uses_loads_and_cubic_metres_independently_of_plan(self):
        self.shift.opened_at = self.FIXED_DAY_SHIFT_OPENED_AT
        self.shift.save(update_fields=['opened_at'])
        self.create_plan_group(equipment=self.excavator, mode=PlanCalculationMode.TONNAGE, value='1000')
        excavator_shift = self.open_equipment_shift(self.excavator)
        for excavator in (self.excavator, self.idle_excavator):
            ExcavatorPlacement.objects.create(excavator=excavator, zone=ExcavatorPlacement.Zone.ACTIVE)
        load_time = self.shift.opened_at + timedelta(minutes=10)

        def trip(status, volume, tonnage, *, loaded_at=load_time, excavator=self.excavator, loading_shift=None):
            return Trip.objects.create(
                truck=self.assigned_truck, excavator=excavator, rock_type=self.rock, dump_point=self.dump_point,
                status=status, loaded_at=loaded_at, loading_shift=loading_shift,
                completed_at=load_time + timedelta(minutes=2) if status == TripStatus.COMPLETED else None,
                volume_m3=volume, tonnage=tonnage,
            )

        with patch('django.utils.timezone.now', return_value=load_time + timedelta(minutes=3)):
            trip(TripStatus.COMPLETED, '49.50', 107, loading_shift=excavator_shift)
            trip(TripStatus.LOADED_WAITING_UNLOAD, 57, 189, loading_shift=excavator_shift)
            trip(TripStatus.UNCONTROLLED, None, 25, loaded_at=None, loading_shift=excavator_shift)
            trip(TripStatus.CANCELLED, 99, 210, loading_shift=excavator_shift)
            trip(TripStatus.COMPLETED, 99, 210, loaded_at=load_time - timedelta(hours=4))
            trip(TripStatus.COMPLETED, 99, 210, loaded_at=self.shift.opened_at.replace(hour=19))
            trip(TripStatus.COMPLETED, 30, 60, excavator=self.idle_excavator)
            dashboard = self.build_dashboard()

        cards = {card['id']: card for card in dashboard['complex_cards']}
        output = {'volume_m3': '106.5', 'dispatched_count': 3}
        self.assertEqual(cards['K-1']['shift_output'], output)
        self.assertEqual(cards['K-1']['plan_unit'], 'т')
        self.assertEqual(cards['K-1']['percent'], 32)
        self.assertFalse(cards['K-2']['plan_has_plan'])
        self.assertEqual(cards['K-2']['shift_output'], {'volume_m3': '30', 'dispatched_count': 1})
        self.assertEqual(dashboard['equipment_cards'][cards['K-1']['card_id']]['shift_output'], output)

    def test_dispatcher_dashboard_does_not_turn_missing_plans_into_zero_percent(self):
        no_group_shift = self.open_equipment_shift(self.downtime_truck, employee_name='Водитель без группы')
        inactive_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='16')
        self.create_plan_group(
            equipment=inactive_truck,
            mode=PlanCalculationMode.TRIPS,
            value='4.00',
            name='Самосвалы NHL inactive',
            is_active=False,
        )
        no_active_shift = self.open_equipment_shift(inactive_truck, employee_name='Водитель без активного плана')

        dashboard = self.build_dashboard()
        trucks_by_name = {tile['name']: tile for tile in dashboard['truck_garage_tiles']}

        self.assertEqual(no_group_shift.plan_status, PlanAssignmentStatus.NO_PLAN_GROUP)
        self.assertEqual(trucks_by_name['12']['plan_status'], PlanAssignmentStatus.NO_PLAN_GROUP)
        self.assertIsNone(trucks_by_name['12']['plan']['percent'])
        self.assertEqual(trucks_by_name['12']['plan_fact_label'], 'Нет группы плана')
        self.assertEqual(no_active_shift.plan_status, PlanAssignmentStatus.NO_ACTIVE_PLAN)
        self.assertEqual(trucks_by_name['16']['plan_status'], PlanAssignmentStatus.NO_ACTIVE_PLAN)
        self.assertIsNone(trucks_by_name['16']['plan']['percent'])
        self.assertEqual(trucks_by_name['16']['plan_fact_label'], 'Нет активного плана')
        self.assertEqual(trucks_by_name['10']['plan_status'], 'plan_not_assigned')
        self.assertIsNone(trucks_by_name['10']['plan']['percent'])
        self.assertEqual(trucks_by_name['10']['plan_fact_label'], 'План не назначен')


class DispatcherDowntimeControlTests(TestCase):
    def setUp(self):
        self.dispatcher = Employee.objects.create(
            full_name='Диспетчер простоев',
            status=Employee.Status.ACTIVE,
        )
        self.dispatcher_role = Role.objects.create(code='dispatcher', name='Горный диспетчер')
        self.dispatcher_access = EmployeeAccess.objects.create(
            employee=self.dispatcher,
            role=self.dispatcher_role,
            access_code='606060',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
            last_login_at=timezone.now(),
        )
        self.dispatcher_shift = EmployeeShift.objects.create(
            employee=self.dispatcher,
            shift_type='day',
            workplace_code='dispatcher',
            opened_at=timezone.now() - timedelta(hours=1),
            opened_by=self.dispatcher,
        )
        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            garage_number='50',
        )
        self.excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            garage_number='5',
        )
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        self.truck_reason = DowntimeReason.objects.create(
            name='Ремонт самосвала — тест диспетчера',
            equipment_type=self.truck_type,
            is_critical=True,
        )
        self.excavator_reason = DowntimeReason.objects.create(
            name='Ожидание самосвалов — тест диспетчера',
            short_label='Ожидание самосвалов',
            equipment_type=self.excavator_type,
        )
        session = self.client.session
        session['employee_access_id'] = self.dispatcher_access.id
        session['active_role_access_id'] = self.dispatcher_access.id
        session['active_role_login_at'] = self.dispatcher_access.last_login_at.isoformat()
        session['active_role_code'] = self.dispatcher_role.code
        session['device_kind'] = 'personal'
        session.save()

    def create_downtime(self, equipment, reason, *, minutes=12):
        subject = Employee.objects.create(
            full_name=f'Сотрудник {equipment.garage_number}',
        )
        return DowntimeEvent.objects.create(
            equipment=equipment,
            employee=subject,
            subject_employee=subject,
            recorded_by=subject,
            reason=reason,
            started_at=timezone.now() - timedelta(minutes=minutes),
            comment='Исходный комментарий',
        )

    def close_downtime(self, event, *, version=None):
        return self.client.post(
            reverse('dispatcher_close_downtime', kwargs={'event_id': event.id}),
            data=json.dumps({
                'state_version': (
                    get_operational_state_version()
                    if version is None
                    else version
                ),
            }),
            content_type='application/json',
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

    def excavator_detail(self, equipment, category='complex'):
        response = self.client.get(
            reverse('dispatcher_equipment_detail', kwargs={'category': category, 'equipment_id': equipment.pk}),
            {'state_version': get_operational_state_version()},
            HTTP_ACCEPT='application/json', HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['card']

    def test_excavator_detail_counts_shipments_per_truck_and_point_in_board_period(self):
        start = timezone.localtime().replace(hour=7, minute=0, second=0, microsecond=0)
        self.dispatcher_shift.opened_at = start + timedelta(minutes=45)
        self.dispatcher_shift.save(update_fields=['opened_at'])
        other = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='99')
        moved = Equipment.objects.create(equipment_type=self.truck_type, garage_number='8')
        HaulAssignment.objects.create(
            truck=moved, excavator=other, status=AssignmentStatus.ACCEPTED, assigned_by=self.dispatcher,
        )
        rock = RockType.objects.create(name='Скальная порода')
        dump = DumpPoint.objects.create(name='Отвал')
        crusher = DumpPoint.objects.create(name='ККД')

        def load(minute, status=TripStatus.COMPLETED, truck=self.truck, excavator=self.excavator, **kwargs):
            at = start + timedelta(minutes=minute)
            Trip.objects.create(
                truck=truck, excavator=excavator, rock_type=rock, dump_point=dump, volume_m3='45.50',
                status=status, loaded_at=at, completed_at=at + timedelta(minutes=10)
                if status == TripStatus.COMPLETED else None, **kwargs,
            )

        load(-1)
        load(0)
        load(20, actual_dump_point=crusher, assigned_dump_point=dump)
        load(40, truck=moved, status=TripStatus.UNCONTROLLED)
        load(55, truck=moved, excavator=other)
        load(60, TripStatus.CANCELLED)
        load(118, TripStatus.LOADED_WAITING_UNLOAD, assigned_dump_point=crusher)
        load(720, truck=moved)
        stop = self.create_downtime(self.excavator, self.excavator_reason)
        DowntimeEvent.objects.filter(pk=stop.pk).update(
            started_at=start - timedelta(minutes=10), ended_at=start + timedelta(minutes=5),
        )
        self.create_downtime(self.truck, self.truck_reason)
        with patch('django.utils.timezone.now', return_value=start + timedelta(hours=2)):
            card = self.excavator_detail(self.excavator)
        report = card['shift_report']['excavator_shift']
        self.assertEqual(card['trip_history_url'], reverse('dispatcher_excavator_trip_history', args=[self.excavator.pk]))
        self.assertEqual(len({row['trip_id'] for row in report['trips']}), 4)
        self.assertEqual(card['shift_output'], {'dispatched_count': 4, 'volume_m3': '182'})
        self.assertEqual(report['volume'], card['shift_output']['volume_m3'])
        self.assertEqual(len(report['trips']), 4)
        self.assertEqual((report['completed'], report['in_transit']), (2, 1))
        self.assertEqual(report['rocks'], [{'label': rock.name, 'count': 4, 'volume': '182'}])
        self.assertEqual([row['truck'] for row in report['trucks']], ['8', '50'])
        self.assertEqual([row['total'] for row in report['trucks']], [1, 3])
        self.assertEqual([row['in_transit'] for row in report['trucks']], [0, 1])
        self.assertEqual([row['completed'] for row in report['trucks']], [0, 2])
        self.assertEqual([row['average'] for row in report['trucks']], ['', '10 мин'])
        self.assertEqual(report['trucks'][1]['volume'], format_dispatcher_plan_number(Decimal('136.50')))
        for column, point in enumerate(report['destinations']):
            self.assertEqual(point['count'], sum(row['counts'][column] for row in report['trucks']))
            self.assertEqual(report['trucks'][1]['counts'][column], {'Отвал': 1, 'ККД': 2}[point['label']])
        self.assertEqual([row['destination'] for row in report['trips']], ['ККД', 'Отвал', 'ККД', 'Отвал'])
        self.assertTrue(report['trips'][0]['loaded'].endswith('08:58'))
        self.assertEqual(report['trips'][0]['unloaded'], '')
        self.assertEqual(report['trips'][2]['assigned'], 'Отвал')
        self.assertEqual(report['trips'][2]['duration'], '10 мин')
        self.assertEqual([row['seconds'] for row in report['downtimes']['rows']], [300])

    def test_excavator_group_details_are_complete_and_do_not_invent_manual_trip_durations(self):
        night = timezone.localtime().replace(hour=19, minute=0, second=0, microsecond=0)
        crusher = DumpPoint.objects.create(name='ККД')
        rock = RockType.objects.create(name='Руда')
        loads = [
            Trip(
                truck=self.truck, excavator=self.excavator, rock_type=rock, dump_point=crusher,
                status=TripStatus.COMPLETED, volume_m3='20', loaded_at=night + timedelta(minutes=i),
                completed_at=night + timedelta(minutes=i + 12),
            )
            for i in range(201)
        ]
        Trip.objects.bulk_create(loads)
        manual = Trip.objects.create(
            truck=self.truck, excavator=self.excavator, rock_type=rock, dump_point=crusher,
            status=TripStatus.COMPLETED, volume_m3='20', completed_at=night + timedelta(hours=8),
        )
        Trip.objects.filter(pk=manual.pk).update(created_at=manual.completed_at)
        with self.assertNumQueries(2):
            report = dispatcher_excavator_report(
                self.excavator, Trip.objects.all(), start=night, end=night + timedelta(hours=12),
                now=night + timedelta(hours=9), open_shifts={}, format_number=format_dispatcher_plan_number,
                plan={'has_plan': True, 'value': Decimal('4000'), 'fact_value': Decimal('4040')},
            )
        self.assertEqual((len(report['trips']), report['trucks'][0]['total']), (202, 202))
        self.assertEqual(report['trucks'][0]['average'], '12 мин')
        self.assertTrue(report['trips'][0]['recorded_only'])
        self.assertTrue(report['trips'][0]['loaded'].endswith('03:00'))
        self.assertEqual(report['trips'][0]['duration'], '')
        self.assertEqual((report['over_plan'], report['plan_gap']), (True, '40'))

    def test_unstaffed_load_remains_counted_after_the_in_transit_indicator_expires(self):
        start = timezone.localtime().replace(hour=7, minute=0, second=0, microsecond=0)
        trip = Trip.objects.create(
            truck=self.truck, excavator=self.excavator, rock_type=RockType.objects.create(name='Руда'),
            dump_point=DumpPoint.objects.create(name='Отвал'), loaded_at=start, status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        for minutes, shifts, moving in [(4, {}, True), (5, {}, False), (10, {self.truck.pk: True}, True)]:
            with self.subTest(minutes=minutes):
                report = dispatcher_excavator_report(
                    self.excavator, Trip.objects.filter(pk=trip.pk), start=start, end=start + timedelta(hours=12),
                    now=start + timedelta(minutes=minutes), open_shifts=shifts, plan=None,
                    format_number=format_dispatcher_plan_number,
                )
                self.assertEqual(report['trucks'][0]['total'], 1)
                self.assertEqual(report['trips'][0]['moving'], moving)
                self.assertEqual(report['in_transit'], int(moving))
                self.assertEqual(report['completed'], 0)

    def test_garage_excavator_has_empty_shift_without_changing_truck_report(self):
        empty = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='99')
        card = self.excavator_detail(empty, 'equipment')
        report = card['shift_report']['excavator_shift']
        self.assertEqual((report['trucks'], report['destinations'], report['trips']), ([], [], []))
        self.assertEqual(report['volume'], '0')
        truck = self.excavator_detail(self.truck, 'equipment')
        self.assertIn('truck_shift', truck['shift_report'])
        self.assertNotIn('excavator_shift', truck['shift_report'])

    def test_dispatcher_closes_downtime_from_matching_excavator_and_truck_cards(self):
        for equipment, reason in (
            (self.excavator, self.excavator_reason),
            (self.truck, self.truck_reason),
        ):
            with self.subTest(equipment=equipment.garage_number):
                downtime = self.create_downtime(equipment, reason)
                original = {
                    'started_at': downtime.started_at,
                    'reason_id': downtime.reason_id,
                    'employee_id': downtime.employee_id,
                    'subject_employee_id': downtime.subject_employee_id,
                    'recorded_by_id': downtime.recorded_by_id,
                    'source': downtime.source,
                    'comment': downtime.comment,
                }

                response = self.close_downtime(downtime)

                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['contract'], 'dispatcher-downtime-close-v1')
                self.assertTrue(response.json()['closed'])
                downtime.refresh_from_db()
                self.assertIsNotNone(downtime.ended_at)
                for field, expected in original.items():
                    self.assertEqual(getattr(downtime, field), expected)
                audit = OperationalStateEvent.objects.filter(
                    event_type='downtime_changed',
                    object_type='DowntimeEvent',
                    object_id=str(downtime.id),
                    reason='Dispatcher:downtime_closed',
                    payload__action='dispatcher_downtime_closed',
                    payload__actor_id=self.dispatcher.id,
                    payload__equipment_id=equipment.id,
                    payload__reason_id=reason.id,
                    payload__source='dispatcher_override',
                ).first()
                self.assertIsNotNone(audit)

    def test_repeated_close_is_idempotent_and_does_not_duplicate_audit(self):
        downtime = self.create_downtime(self.excavator, self.excavator_reason)
        requested_version = get_operational_state_version()

        first = self.close_downtime(downtime, version=requested_version)
        downtime.refresh_from_db()
        ended_at = downtime.ended_at
        second = self.close_downtime(downtime, version=requested_version)

        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertTrue(second.json()['already_closed'])
        self.assertFalse(second.json()['closed'])
        downtime.refresh_from_db()
        self.assertEqual(downtime.ended_at, ended_at)
        self.assertEqual(
            OperationalStateEvent.objects.filter(
                reason='Dispatcher:downtime_closed',
                object_id=str(downtime.id),
            ).count(),
            1,
        )

    def test_stale_card_does_not_close_current_downtime(self):
        downtime = self.create_downtime(self.truck, self.truck_reason)

        response = self.close_downtime(
            downtime,
            version=get_operational_state_version() + 1,
        )

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error'], 'stale_board')
        downtime.refresh_from_db()
        self.assertIsNone(downtime.ended_at)
        self.assertFalse(
            OperationalStateEvent.objects.filter(
                reason='Dispatcher:downtime_closed',
                object_id=str(downtime.id),
            ).exists()
        )

    def test_closed_dispatcher_shift_blocks_downtime_close(self):
        downtime = self.create_downtime(self.excavator, self.excavator_reason)
        self.dispatcher_shift.closed_at = timezone.now()
        self.dispatcher_shift.save(update_fields=['closed_at'])

        response = self.close_downtime(downtime)

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error'], 'dispatcher_shift_required')
        downtime.refresh_from_db()
        self.assertIsNone(downtime.ended_at)

    def test_inactive_role_blocks_downtime_close_before_mutation(self):
        downtime = self.create_downtime(self.excavator, self.excavator_reason)

        with patch(
            'trips.views.role_session_state',
            return_value={'is_active': False},
        ):
            response = self.close_downtime(downtime)

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error'], 'inactive_role')
        downtime.refresh_from_db()
        self.assertIsNone(downtime.ended_at)
        self.assertFalse(
            OperationalStateEvent.objects.filter(
                reason='Dispatcher:downtime_closed',
                object_id=str(downtime.id),
            ).exists()
        )

    def test_unauthenticated_close_is_forbidden(self):
        downtime = self.create_downtime(self.truck, self.truck_reason)

        response = Client().post(
            reverse('dispatcher_close_downtime', kwargs={'event_id': downtime.id}),
            data=json.dumps({'state_version': get_operational_state_version()}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 403, response.content)
        downtime.refresh_from_db()
        self.assertIsNone(downtime.ended_at)

    def test_dashboard_and_detail_payloads_expose_only_matching_active_downtime(self):
        excavator_downtime = self.create_downtime(
            self.excavator,
            self.excavator_reason,
            minutes=17,
        )
        truck_downtime = self.create_downtime(
            self.truck,
            self.truck_reason,
            minutes=9,
        )
        dashboard = build_dispatcher_dashboard_context(
            dispatcher_shift=self.dispatcher_shift,
            active_trips=Trip.objects.none(),
            pending_assignments=HaulAssignment.objects.none(),
            accepted_assignments=HaulAssignment.objects.none(),
            recent_completed_trips=Trip.objects.none(),
            open_shifts=EmployeeShift.objects.filter(closed_at__isnull=True).exclude(pk=self.dispatcher_shift.pk),
            open_mechanic_downtimes=DowntimeEvent.objects.filter(ended_at__isnull=True).select_related('reason'),
            trucks=Equipment.objects.filter(equipment_type=self.truck_type),
            excavators=Equipment.objects.filter(equipment_type=self.excavator_type),
            recent_dispatcher_actions=[],
        )
        complex_card = next(
            card for card in dashboard['complex_cards']
            if card['equipment_card_id'] == str(self.excavator.id)
        )

        self.assertEqual(complex_card['active_downtime']['event_id'], excavator_downtime.id)
        self.assertEqual(
            dashboard['equipment_cards'][f'complex-equipment-{self.excavator.id}']['downtime']['event_id'],
            excavator_downtime.id,
        )
        self.assertEqual(
            dashboard['equipment_cards'][str(self.truck.id)]['downtime']['event_id'],
            truck_downtime.id,
        )

    def test_dispatcher_board_renders_excavator_timer_and_card_close_control(self):
        self.create_downtime(self.excavator, self.excavator_reason)

        response = self.client.get(reverse('dispatcher_control'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="complex-downtime-status"')
        self.assertContains(response, 'data-gd-downtime-timer')
        self.assertContains(response, 'data-gd-detail-downtime-close')
        self.assertContains(response, 'data-dispatcher-downtime-close-url-template=')

    def test_dispatcher_complexes_stay_in_number_order_through_a_downtime_and_resume(self):
        cat = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='CAT-9')
        last = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='10')
        for excavator in (last, cat):
            ExcavatorPlacement.objects.create(excavator=excavator, zone=ExcavatorPlacement.Zone.ACTIVE)

        def assert_order():
            url = reverse('dispatcher_control')
            response = self.client.get(url)
            zones = response.context['dispatcher_dashboard']['complex_zones']
            self.assertEqual([zone['id'] for zone in zones[:3]], ['K-5', 'K-CAT-9', 'K-10'])
            self.assertTrue(all(zone['is_empty'] for zone in zones[3:]))
            fragment = self.client.get(url, {'_operational_fragment': 'dispatcher'})
            self.assertEqual(fragment.status_code, 200)
            markup = fragment.json()['html']
            ids = [f'data-zone-id="equipment-{machine.pk}"' for machine in (self.excavator, cat, last)]
            self.assertEqual([markup.index(key) for key in ids], sorted(markup.index(key) for key in ids))
            return zones[2]

        self.assertFalse(assert_order()['active_downtime']['active'])
        downtime = self.create_downtime(last, self.excavator_reason)
        self.assertEqual(assert_order()['active_downtime']['event_id'], downtime.pk)
        self.assertEqual(self.close_downtime(downtime).status_code, 200)
        self.assertFalse(assert_order()['active_downtime']['active'])


class ExcavatorWorkServerIntegrationTests(TestCase):
    def create_configured_rock(
        self,
        name='Переходная руда',
        *,
        density='2.0500',
        loosening_factor='1.5000',
        volume_m3='49.40',
    ):
        rock = RockType.objects.create(
            name=name,
            density=density,
            loosening_factor=loosening_factor,
        )
        TruckCapacityRule.objects.create(
            equipment_model=self.truck_model,
            rock_type=rock,
            volume_m3=volume_m3,
        )
        return rock

    def create_registered_driver_shift(self, truck, *, full_name='Петров П.П.', access_code='200000'):
        driver_role, _ = Role.objects.get_or_create(
            code='driver',
            defaults={'name': 'Водитель'},
        )
        driver = Employee.objects.create(
            full_name=full_name,
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        access = EmployeeAccess.objects.create(
            employee=driver,
            role=driver_role,
            access_code=access_code,
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        dormitory, _ = Dormitory.objects.get_or_create(number='5')
        block, _ = DormitoryBlock.objects.get_or_create(dormitory=dormitory, name='Блок 1')
        section, _ = DormitorySection.objects.get_or_create(block=block, name='А')
        DriverPrimaryRegistration.objects.create(
            employee=driver,
            dormitory_section=section,
        )
        shift = EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            opened_at=timezone.now(),
            opened_by=driver,
        )
        return driver, access, shift

    def create_driver_assignment(self, truck, *, driver=None, shift=None, status=AssignmentStatus.ACCEPTED):
        return EquipmentAssignment.objects.create(
            employee=driver or self.driver,
            equipment=truck,
            shift=shift,
            assigned_by=self.operator,
            status=status,
        )

    def setUp(self):
        upsert_default_equipment_states()
        self.role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        self.operator = Employee.objects.create(
            full_name='Машинист ЭКГ',
            status=Employee.Status.ACTIVE,
        )
        self.access = EmployeeAccess.objects.create(
            employee=self.operator,
            role=self.role,
            access_code='300000',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.excavator_model = EquipmentModel.objects.create(
            equipment_type=self.excavator_type,
            name='Экскаватор 4000 тест',
            fuel_capacity_limit_l=7000,
        )
        self.truck_model = EquipmentModel.objects.create(
            equipment_type=self.truck_type,
            name='БелАЗ 7513D',
        )
        self.truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.truck_model,
            garage_number='21',
        )
        self.other_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='99')
        self.excavator = Equipment.objects.create(equipment_type=self.excavator_type, model=self.excavator_model, garage_number='12')
        self.other_excavator = Equipment.objects.create(equipment_type=self.excavator_type, model=self.excavator_model, garage_number='13')
        self.rock = RockType.objects.create(
            name='Первичная сульфидная руда',
            density='2.5800',
            loosening_factor='1.5000',
        )
        self.capacity_rule = TruckCapacityRule.objects.create(
            equipment_model=self.truck_model,
            rock_type=self.rock,
            volume_m3='49.40',
        )
        self.dump_point = DumpPoint.objects.create(name='Дробилка')
        self.driver, self.driver_access, self.truck_shift = self.create_registered_driver_shift(
            self.truck,
            full_name='Петров П.П.',
            access_code='200021',
        )
        self.reason = DowntimeReason.objects.get(name='Ожидание самосвалов')
        self.reason.equipment_type = self.excavator_type
        self.reason.show_for_excavator_operator = True
        self.reason.save(update_fields=['equipment_type', 'show_for_excavator_operator'])
        EmployeeShift.objects.create(
            employee=self.operator,
            shift_type='day',
            equipment=self.excavator,
            start_fuel='100.00',
            start_engine_hours='1200.00',
            opened_at=timezone.now(),
        )
        EquipmentAssignment.objects.create(
            employee=self.operator,
            role=self.role,
            equipment=self.excavator,
            shift_type='day',
            assigned_by=self.operator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        HaulAssignment.objects.create(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        HaulAssignment.objects.create(
            truck=self.other_truck,
            excavator=self.other_excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        session = self.client.session
        session['employee_access_id'] = self.access.id
        session.save()

    def test_excavator_work_uses_project_realtime_and_reference_data(self):
        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-realtime-screen')
        self.assertContains(response, '{name: "excavator", role: "excavator_operator", mode: "custom"')
        self.assertContains(response, 'customRefresh: true')
        self.assertContains(response, reverse('excavator_manifest'))
        self.assertContains(response, 'rel="manifest"')
        self.assertContains(response, '/static/css/excavator-work-v55.css')
        self.assertContains(response, '/static/css/excavator-work-v55-final.css')
        self.assertContains(response, '/static/css/excavator-work-v55-shift.css')
        self.assertContains(response, '/static/css/mobile-face-unified-v1.css')
        self.assertContains(response, '/excavator-sw.js')
        self.assertContains(response, 'data-app-service-worker-scope="/excavator/"')
        self.assertNotContains(response, 'navigator.serviceWorker.register("/excavator-sw.js"')
        self.assertContains(response, EXCAVATOR_SHELL_VERSION)
        self.assertContains(
            response,
            f'/static/js/excavator-field-outbox-v1.js?v={EXCAVATOR_SHELL_VERSION}',
        )
        self.assertContains(
            response,
            f'/static/js/realtime-client.js?v={STATIC_ASSET_RELEASE}-{EXCAVATOR_SHELL_VERSION}"',
        )
        self.assertContains(response, '/static/css/excavator-offline-v1.css?v=1')
        self.assertContains(response, 'data-eo-offline-sync-url="/offline-events/sync/"')
        self.assertContains(response, '/static/js/mobile-shift-unified-v1.js')
        self.assertIn(
            'window.MobileShiftHold.bind(shiftButton',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertContains(response, 'mobile-shift__version')
        self.assertContains(
            response,
            f"Версия {EXCAVATOR_SHELL_VERSION.rsplit('-v', 1)[-1]}",
        )
        self.assertContains(response, '/static/js/mobile-operational-sounds-v1.js')
        self.assertContains(response, 'data-mobile-sound-profile="excavator"')
        self.assertContains(response, 'data-mobile-sound-base="/static/audio/excavator/"')
        self.assertIn(
            'playExcavatorAssignmentAlerts(operations)',
            excavator_screen_script('excavator-work-feedback-v1.js'),
        )
        self.assertIn(
            'window.handleOperationalStateSignals = function (context)',
            excavator_screen_script('excavator-work-feedback-v1.js'),
        )
        self.assertContains(response, 'data-assignment-id=')
        self.assertIn(
            'action === "close" ? "shift_end" : "shift_start"',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn(
            'action === "close" ? "voice_shift_closed" : "voice_shift_opened"',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn('card.dataset.eoLoadActionId', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('actionOwner.dataset.eoCancelActionId', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('shiftPendingActionId', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertContains(response, 'data-eo-shift-scroll')
        self.assertContains(response, 'data-eo-shift-inputs')

        self.assertContains(response, 'data-mobile-shift-role="excavator"')
        self.assertContains(response, 'data-mobile-shift-field="fuel"')
        self.assertContains(response, 'data-mobile-shift-field="fuel_limit"')
        self.assertContains(response, 'mobile-shift__field--reference')
        self.assertContains(response, 'Топливо в литрах')
        self.assertContains(response, 'Бак 7000 л')
        self.assertContains(
            response,
            '<strong data-eo-shift-fuel-liters>0</strong><em>л</em>',
            html=True,
        )
        self.assertContains(response, 'data-mobile-shift-field="engine_hours"')
        self.assertNotContains(response, 'data-mobile-shift-field="mileage"')
        self.assertNotContains(response, 'data-eo-shift-review')
        self.assertNotContains(response, 'Проверить показания')
        self.assertIn(
            'shiftScreen.dataset.eoShiftDirty === "true"',
            excavator_screen_script('excavator-work-runtime-v1.js'),
        )
        self.assertNotContains(response, 'firstErrorField.scrollIntoView')
        self.assertIn(
            'var isSoftBlocked = shiftServerBlocked || !validation.valid;',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn('shiftButton.disabled = false;', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn(
            'shiftButton.setAttribute("aria-disabled", isSoftBlocked ? "true" : "false");',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn('canStart: function ()', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('onBlockedPress: function ()', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertNotContains(response, 'class="eo-pin-icon"')
        self.assertContains(response, 'class="eo-face-coordinates"')
        self.assertContains(response, 'class="eo-face-rock"')
        self.assertNotContains(response, 'data-eo-shift-mileage')
        self.assertContains(response, 'class="eo-downtime-state-dot"')
        self.assertContains(response, 'eo-downtime-state-icon-play')
        self.assertContains(response, 'eo-downtime-state-icon-pause')
        self.assertContains(response, 'data-eo-active-duration')
        self.assertNotContains(response, 'data-eo-active-title')
        self.assertContains(response, 'data-eo-active-reason-id')
        self.assertContains(response, 'data-eo-apply-settings')
        self.assertContains(response, 'data-eo-settings-available="true"')
        self.assertContains(response, 'data-eo-face-settings-available="true"')
        self.assertNotContains(response, 'data-eo-face-inactive-notice')
        self.assertContains(response, 'aria-label="Применить настройки"')
        self.assertNotContains(response, 'data-eo-hold-label="Применить настройки"')
        self.assertContains(response, 'data-eo-settings-applied="')
        self.assertContains(response, 'data-eo-settings-applied="false"')
        self.assertIn('appliedExcavatorSettingsSnapshot', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn(
            'currentExcavatorSettingsSnapshot() !== appliedExcavatorSettingsSnapshot',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn(
            'projectAutomaticTransfer(event)',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn('? "events"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertContains(response, 'Простои')
        self.assertContains(response, '>Работа</span>')
        self.assertContains(response, '>Простой</span>')
        self.assertContains(response, 'mm-mobile-nav-icon')
        self.assertContains(response, 'data-eo-tab="shift" data-eo-pwa-update-nav-target')
        self.assertIn(
            'tab.setAttribute("aria-current", "page")',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn('if (name !== "events") return;', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('syncDowntimeStatus()', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('cache: "no-store"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertNotContains(response, 'class="eo-nav-clock"')
        self.assertNotContains(response, 'class="eo-nav-bell"')
        self.assertNotContains(response, 'data-eo-icon-idle')
        nav_css = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'excavator-work-v55-shift.css'
        ).read_text(encoding='utf-8')
        self.assertIn('.mm-mobile-nav-item.is-active.has-pwa-update', nav_css)
        self.assertIn('.mm-mobile-nav-item:not(.is-active).has-pwa-update', nav_css)
        self.assertNotContains(response, 'Отпустить сюда')
        self.assertIn('resolveExcavatorUpdateVersion', excavator_screen_script('excavator-work-pwa-v1.js'))
        self.assertIn('renderUpdateModal', excavator_screen_script('excavator-work-pwa-v1.js'))
        self.assertNotContains(response, 'fetchServerVersion')
        self.assertNotContains(response, '?version_check')
        self.assertIn('serverContractVersion', excavator_screen_script('excavator-work-pwa-v1.js'))
        self.assertIn('syncContractState', excavator_screen_script('excavator-work-pwa-v1.js'))
        self.assertIn('normalizeExcavatorVersion', excavator_screen_script('excavator-work-pwa-v1.js'))
        self.assertNotContains(response, '<button class="eo-shift-update-button"')
        self.assertNotContains(response, 'data-eo-pwa-update-check-label')
        self.assertNotContains(response, 'data-eo-pwa-update-check-version')
        self.assertNotContains(response, 'data-eo-refresh-work')
        self.assertNotContains(response, 'js/push-notifications.js')
        self.assertNotContains(response, 'Сверьте с фактом')
        self.assertNotContains(response, 'eo-shift-attention-label')
        self.assertContains(response, 'Обновить')
        self.assertContains(response, 'data-eo-pwa-update-apply')
        self.assertNotContains(response, 'runManualUpdateCheck')
        self.assertNotContains(response, 'Проверка...')

    def test_excavator_work_exposes_durable_offline_outbox_contract(self):
        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, EXCAVATOR_SHELL_VERSION)
        self.assertContains(
            response,
            f'/static/js/excavator-field-outbox-v1.js?v={EXCAVATOR_SHELL_VERSION}',
        )
        self.assertContains(response, '/static/css/excavator-offline-v1.css?v=1')
        self.assertContains(response, 'data-eo-offline-sync-url="/offline-events/sync/"')
        self.assertIn('"excavator.trip.loaded"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('"excavator.trip.loaded.cancelled"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('"excavator.downtime.started"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('"excavator.downtime.ended"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('"excavator.shift.closed"', excavator_screen_script('excavator-work-screen-v1.js'))

    def test_browser_excavator_keeps_automatic_pwa_update_ui_without_manual_controls(self):
        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<span class="eo-current-app-version" aria-label="Текущая версия приложения">')
        self.assertContains(response, '<div class="eo-mobile-update-modal" data-eo-pwa-update-modal hidden>')
        self.assertContains(response, '<span class="mm-mobile-update-badge" data-eo-pwa-update-badge')
        self.assertContains(response, 'data-eo-tab="shift" data-eo-pwa-update-nav-target')
        self.assertContains(response, 'data-eo-pwa-update-apply')
        self.assertNotContains(response, '<button class="eo-shift-update-button"')
        self.assertNotContains(response, 'runManualUpdateCheck')
        self.assertNotContains(response, 'data-eo-refresh-work')

    def test_excavator_work_renders_readonly_instead_of_redirect_loop_for_stale_session(self):
        active_generation = timezone.now()
        self.access.last_login_at = active_generation
        self.access.save(update_fields=['last_login_at'])
        session = self.client.session
        session['active_role_access_id'] = self.access.id
        session['active_role_login_at'] = (
            active_generation - timedelta(minutes=1)
        ).isoformat()
        session['active_role_code'] = 'excavator_operator'
        session.save()

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-inactive-role-banner')
        self.assertContains(response, 'data-inactive-role-reclaim')
        self.assertContains(response, 'Продолжить здесь')

    def test_excavator_work_renders_twelve_assigned_trucks_without_hidden_overflow(self):
        for index in range(11):
            truck = Equipment.objects.create(
                equipment_type=self.truck_type,
                model=self.truck_model,
                garage_number=str(30 + index),
            )
            HaulAssignment.objects.create(
                truck=truck,
                excavator=self.excavator,
                status=AssignmentStatus.ACCEPTED,
            )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['truck_cards']), 12)
        self.assertContains(
            response,
            'class="eo-truck-grid eo-dashboard-truck-grid is-many is-rows-4"',
        )
        self.assertContains(response, 'data-eo-dashboard-truck', count=12)
        self.assertNotContains(response, 'eo-dashboard-truck-overflow')
        self.assertContains(response, '<strong>40</strong>', html=True)
        shift_css = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'excavator-work-v55-shift.css'
        ).read_text(encoding='utf-8')
        self.assertIn(
            '.eo-dashboard-truck-grid.is-rows-4 {\n'
            '        grid-template-columns: repeat(6, minmax(0, 1fr)) !important;\n'
            '        grid-template-rows: repeat(2, minmax(0, 1fr)) !important;',
            shift_css,
        )
        self.assertIn(
            '.eo-dashboard-truck-grid.is-rows-4 .eo-dashboard-truck-card em {\n'
            '        display: block !important;',
            shift_css,
        )
        self.assertIn('white-space: normal !important;', shift_css)

    def test_native_excavator_hides_pwa_update_ui_without_manual_refresh(self):
        response = self.client.get(
            reverse('excavator_work'),
            HTTP_USER_AGENT='Mozilla/5.0 CopperResourcesNative/excavator',
        )

        self.assertEqual(response.status_code, 200)
        # Метка без версии — старая сборка. Версию оболочки показывать нельзя:
        # её примут за версию приложения. Лучше не показывать ничего.
        self.assertContains(response, 'class="eo-current-app-version native-app-version"')
        self.assertContains(response, 'data-native-app-version=""')
        self.assertContains(response, 'data-native-client-version=""', count=1)
        self.assertContains(response, 'aria-label="Текущая версия приложения" hidden')
        self.assertNotContains(response, '<button class="eo-shift-update-button"')
        self.assertNotContains(response, '<div class="eo-mobile-update-modal" data-eo-pwa-update-modal')
        self.assertNotContains(response, '<span class="mm-mobile-update-badge" data-eo-pwa-update-badge')
        self.assertNotContains(response, 'data-eo-tab="shift" data-eo-pwa-update-nav-target')
        self.assertNotContains(response, 'runManualUpdateCheck')
        self.assertNotContains(response, 'data-eo-refresh-work')

    def test_native_excavator_shows_real_app_version_when_reported(self):
        """Приложение сообщает свою версию — показываем именно её, а не
        версию веб-оболочки, которую в приложении понять невозможно."""
        response = self.client.get(
            reverse('excavator_work'),
            HTTP_USER_AGENT='Mozilla/5.0 (Linux; Android 13; wv) CopperResourcesNative/excavator/0.1.4 Mobile Safari/537.36',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<span class="eo-current-app-version native-app-version"')
        self.assertContains(response, 'data-native-app-version="0.1.4"')
        self.assertContains(response, 'data-native-client-version="0.1.4"', count=1)
        self.assertContains(response, 'Версия 0.1.4')
        # Проверяем именно сам элемент версии: строка «excavator-mobile-shell-»
        # встречается на странице и в других местах (регистрация service
        # worker, метаданные), поэтому голый поиск подстроки ложно падает.
        self.assertNotContains(
            response,
            'aria-label="Текущая версия приложения">Версия excavator-mobile-shell-',
        )

    def test_excavator_work_disables_apply_button_for_saved_settings(self):
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            loading_horizon='125',
            loading_block='4',
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-eo-settings-applied="true"')
        self.assertContains(response, 'disabled aria-disabled="true" aria-label="Настройки уже применены"')
        html = response.content.decode('utf-8')
        dump_marker = f'data-eo-dump-select="{self.dump_point.id}"'
        dump_marker_index = html.index(dump_marker)
        dump_tag = html[html.rfind('<button', 0, dump_marker_index):html.index('>', dump_marker_index) + 1]
        self.assertIn('status-gray is-selected is-dump-applied', dump_tag)
        self.assertIn('data-eo-dump-persisted="true"', dump_tag)
        self.assertIn('aria-label="Дробилка. Активная точка разгрузки."', dump_tag)
        self.assertNotIn('is-dump-pending"', dump_tag)
        self.assertIn('registration && registration.active', excavator_screen_script('excavator-work-pwa-v1.js'))
        self.assertNotContains(response, 'newVersion || "new"')
        self.assertNotContains(response, 'registration.active || navigator.serviceWorker.controller')
        self.assertContains(response, reverse('excavator_work_settings'))
        self.assertContains(response, reverse('excavator_shift_action'))
        self.assertContains(response, reverse('excavator_truck_loaded_cancel'))

        self.assertIn('eo-truck-detail-cards-data', excavator_screen_script('excavator-work-runtime-v1.js'))
        self.assertContains(response, 'data-eo-truck-detail')
        self.assertContains(response, 'data-eo-truck-detail-id')
        self.assertIn('openTruckDetailCard', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertContains(response, 'excavator-dashboard-drag-v1.js')
        drag_module = excavator_screen_script('excavator-dashboard-drag-v1.js')
        self.assertIn('holdTimer', drag_module)
        self.assertIn('longPressOpened', drag_module)
        self.assertIn('truck-drag-preview', drag_module)
        self.assertContains(response, 'data-eo-shift-url')
        self.assertContains(response, 'data-eo-truck-loaded-cancel-url')
        self.assertContains(response, 'data-eo-shift-button')
        self.assertContains(response, 'data-eo-shift-action="close"')
        self.assertContains(response, reverse('logout'))
        self.assertContains(response, 'data-eo-logout-button')
        self.assertContains(response, 'data-eo-logout-url')
        self.assertContains(response, 'data-eo-shift-label')
        self.assertContains(response, 'data-mobile-shift-label')
        self.assertContains(response, 'Показатели техники')
        self.assertContains(response, 'Итог смены')
        self.assertNotContains(response, 'eo-shift-face-panel')
        self.assertNotContains(response, 'eo-shift-dump-panel')
        self.assertNotContains(response, 'eo-shift-rock')
        self.assertNotContains(response, 'eo-shift-dump-list')
        self.assertContains(response, 'data-eo-screen="face"')
        self.assertContains(response, 'Забой')
        self.assertContains(response, 'Точки разгрузки')
        self.assertContains(response, 'Техника')
        self.assertContains(response, 'Состояние')
        self.assertContains(response, 'data-eo-shift-fuel')
        self.assertContains(response, '<em>л</em>')
        self.assertNotContains(response, 'data-eo-shift-mileage')
        self.assertNotContains(response, '<em>км</em>')
        self.assertContains(response, '<em>м/ч</em>')
        self.assertContains(response, 'Факт')
        self.assertContains(response, '0 м³')
        self.assertContains(response, '<em data-eo-local-shift-fact-meta>0 маш.</em>')
        self.assertNotContains(response, 'Факт</span><strong>0 рейс.</strong>')
        self.assertNotContains(response, 'data-eo-open-face-settings')
        self.assertNotContains(response, '+ Добавить')
        self.assertIn(
            'Удерживайте 1 секунду, чтобы закрыть смену',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertContains(response, 'Удерживайте 2 секунды, чтобы выйти')
        self.assertContains(response, 'data-eo-settings-url')
        self.assertContains(response, 'data-eo-rock-select')
        self.assertContains(response, 'data-eo-dump-points-input')
        self.assertIn('dump_point_ids', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertContains(response, 'data-eo-apply-settings')
        self.assertContains(response, 'aria-label="Настройки уже применены"')
        self.assertNotContains(response, 'Удерживайте 2 секунды, чтобы применить настройки')
        self.assertIn('window.applyOperationalStateRefresh', excavator_screen_script('excavator-work-runtime-v1.js'))
        self.assertIn('refreshExcavatorWorkFromServer', excavator_screen_script('excavator-work-runtime-v1.js'))
        self.assertIn('function hasExcavatorRelevantEvents', excavator_screen_script('excavator-work-runtime-v1.js'))
        self.assertIn(
            'return Array.isArray(events) && events.length > 0;',
            excavator_screen_script('excavator-work-runtime-v1.js'),
        )
        self.assertContains(response, 'data-eo-pwa-update-modal')
        self.assertContains(response, 'data-eo-pwa-update-badge')
        self.assertNotContains(response, 'data-eo-refresh-work')
        self.assertRegex(
            excavator_screen_script('excavator-work-screen-v1.js'),
            r'refreshExcavatorWorkFromServer\(\{\s*preserveTab:\s*true,\s*'
            r'pendingOwner:\s*"shift",\s*suppressAssignmentAlert:\s*true\s*\}\)',
        )
        self.assertIn(
            'shiftScreen.dataset.eoShiftDirty = "false"',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertContains(response, 'class="eo-dashboard-head"')
        self.assertContains(response, 'class="eo-dashboard-main-zone"')
        self.assertContains(response, 'class="eo-dashboard-dump-zone"')
        self.assertContains(response, 'data-eo-screen="trucks" data-eo-work-available="true"')
        self.assertNotContains(response, 'data-eo-screen="trucks" data-eo-work-available="true" aria-disabled="true"')
        self.assertContains(response, 'class="eo-dashboard-plan-widget"')
        self.assertContains(response, 'aria-label="Открыть почасовой отчёт. Нет активного плана"')
        self.assertNotContains(response, '<small>Выполнение нормы</small>')
        self.assertContains(response, 'class="eo-topbar-cell eo-shift-kind-cell"')
        self.assertContains(response, 'class="eo-shift-status-text"')
        self.assertContains(response, 'Смена 1')
        self.assertNotContains(response, 'class="eo-sun-icon"')
        self.assertContains(response, 'Гор. 125')
        self.assertContains(response, 'Бл. 4')
        self.assertContains(response, 'class="eo-face-rock">Первичная сульфидная руда</span>')
        self.assertNotContains(response, 'class="eo-dashboard-info"')
        self.assertNotContains(response, 'Назначенные самосвалы')
        self.assertContains(response, 'data-eo-dashboard-truck')
        self.assertContains(response, 'data-plan-percent=""')
        self.assertContains(response, 'data-plan-loop-percent=""')
        self.assertContains(response, 'data-plan-completed-loops="0"')
        self.assertContains(response, 'data-plan-status="no_active_plan"')
        self.assertContains(response, 'data-plan-status="no_plan_group"')
        self.assertContains(response, 'class="mm-mobile-bottom-nav"')
        self.assertNotContains(response, 'class="bottom-nav"')
        self.assertContains(response, 'class="eo-reason-grid mobile-downtime__reasons"')
        self.assertNotContains(response, 'class="eo-event-actions"')
        self.assertIn('Перегон', [card['name'] for card in response.context['downtime_reason_cards']])
        self.assertContains(response, 'data-eo-dump-target')
        # Рядов столько, сколько карточек. Три зарезервированных ряда на один
        # самосвал держали пустую середину экрана внутри области самосвалов, и
        # точкам разгрузки её было не отдать — а им её не хватало на номера.
        self.assertEqual(len(response.context['truck_cards']), 1)
        self.assertContains(response, 'class="eo-truck-grid eo-dashboard-truck-grid is-rows-1"')
        self.assertIn('addEventListener("pointerdown"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertNotContains(response, 'document.elementFromPoint')
        self.assertIn('findIntersectingTarget', drag_module)
        self.assertContains(response, 'data-eo-dump-queue-modal')
        self.assertContains(response, 'data-eo-dump-queue-gesture-hint')
        self.assertIn('isReturnReady', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('event.clientY <= dialogRect.top + 12', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertNotContains(response, 'data-eo-dump-return-zone')
        self.assertIn('truck_loaded_cancel', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertContains(response, 'Ожидание самосвалов')
        self.assertContains(response, 'Дробилка')
        self.assertContains(response, 'Первичная сульфидная руда')
        self.assertContains(response, '21')
        self.assertEqual([card['number'] for card in response.context['truck_cards']], ['21'])
        self.assertEqual(response.context['truck_cards'][0]['equipment_state_code'], 'assigned')
        self.assertEqual(response.context['truck_cards'][0]['status_key'], 'blue')
        self.assertEqual(response.context['truck_cards'][0]['status_label'], 'Назначена')
        self.assertIsNone(response.context['truck_cards'][0]['plan_percent'])
        self.assertEqual(response.context['truck_cards'][0]['plan_status'], 'no_plan_group')
        self.assertEqual(response.context['truck_cards'][0]['plan_status_key'], 'no_plan_group')
        self.assertContains(response, 'data-plan-status="no_plan_group"')
        self.assertTrue(response.context['truck_cards'][0]['can_drag'])
        self.assertTrue(response.context['truck_cards'][0]['can_load'])
        self.assertFalse(response.context['truck_cards'][0]['is_locked'])
        self.assertContains(response, 'Назначена')
        self.assertContains(response, 'data-eo-equipment-state="assigned"')
        self.assertContains(response, 'data-eo-can-load="1"')
        self.assertIn(
            'card.dataset.eoEquipmentState = "loaded_waiting_unload";',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertNotContains(response, 'ожидает сервер')
        self.assertNotContains(response, 'Под погрузкой')
        self.assertContains(response, 'mobile-shift__action--danger')

    def test_excavator_work_keeps_fallback_dump_point_as_applyable_draft(self):
        session = self.client.session
        session['excavator_work_settings'] = {
            str(self.excavator.id): {
                'rock_type_id': self.rock.id,
                'dump_point_ids': [999999],
                'loading_horizon': '125',
                'loading_block': '4',
            },
        }
        session.save()

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-eo-settings-applied="false"')
        self.assertContains(response, 'aria-disabled="false" aria-label="Применить настройки"')
        html = response.content.decode('utf-8')
        dump_marker = f'data-eo-dump-select="{self.dump_point.id}"'
        dump_marker_index = html.index(dump_marker)
        dump_tag = html[html.rfind('<button', 0, dump_marker_index):html.index('>', dump_marker_index) + 1]
        self.assertIn('is-selected is-dump-pending', dump_tag)
        self.assertIn('data-eo-dump-persisted="false"', dump_tag)
        self.assertNotIn('is-dump-applied', dump_tag)

    def test_excavator_work_keeps_fallback_rock_as_applyable_draft(self):
        session = self.client.session
        session['excavator_work_settings'] = {
            str(self.excavator.id): {
                'rock_type_id': 999999,
                'dump_point_ids': [self.dump_point.id],
                'loading_horizon': '125',
                'loading_block': '4',
            },
        }
        session.save()

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-eo-settings-applied="false"')
        self.assertContains(response, 'aria-disabled="false" aria-label="Применить настройки"')
        self.assertEqual(response.context['current_rock'], self.rock)
        html = response.content.decode('utf-8')
        dump_marker = f'data-eo-dump-select="{self.dump_point.id}"'
        dump_marker_index = html.index(dump_marker)
        dump_tag = html[html.rfind('<button', 0, dump_marker_index):html.index('>', dump_marker_index) + 1]
        self.assertIn('is-selected is-dump-applied', dump_tag)
        self.assertIn('data-eo-dump-persisted="true"', dump_tag)

    def test_excavator_progress_cycle_visual_context_preserves_completed_boundaries(self):
        cases = {
            0: (0, 0, ''),
            45: (45, 0, 'green'),
            99: (99, 0, 'green'),
            100: (100, 0, 'green'),
            125: (25, 1, 'amber'),
            235: (35, 2, 'cyan'),
            346: (46, 3, 'orange'),
            999: (99, 9, 'orange'),
        }

        for percent, (loop_percent, completed_loops, phase) in cases.items():
            with self.subTest(percent=percent):
                visual = progress_cycle_visual_context(percent)
                self.assertEqual(visual['loop_progress'], loop_percent)
                self.assertEqual(visual['completed_loops'], completed_loops)
                self.assertEqual(visual['phase'], phase)
                self.assertEqual(visual['has_completed_loops'], completed_loops > 0)

    def test_excavator_work_renders_readonly_truck_detail_card_data(self):
        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        detail_cards = response.context['truck_detail_cards']
        detail = detail_cards[str(self.truck.id)]
        self.assertEqual(detail['type'], 'Самосвал')
        self.assertEqual(detail['label'], '21')
        self.assertEqual(detail['status_label'], 'Назначена')
        self.assertEqual(detail['category'], 'truck')
        self.assertTrue(detail['can_load'])
        self.assertTrue(detail['can_drag'])
        self.assertEqual(detail['equipment_state_code'], 'assigned')
        self.assertEqual(detail['color_group'], 'blue')
        self.assertEqual(detail['css_class'], 'status-blue')
        self.assertEqual(detail['load_block_reason_code'], '')
        self.assertEqual(detail['load_block_reason_label'], '')
        detail_labels = {row['label']: row['value'] for row in detail['details']}
        self.assertEqual(detail_labels['Гаражный N'], '21')
        self.assertEqual(detail_labels['Состояние'], 'Назначена')
        self.assertEqual(detail_labels['Доступность'], 'Доступен для погрузки')
        self.assertEqual(detail_labels['Назначение'], 'принято')
        self.assertIn('Рейсы смены', detail_labels)
        self.assertIn('План смены', detail_labels)
        self.assertIn('metrics', detail['shift_report'])
        self.assertContains(response, f'"{self.truck.id}"')
        self.assertContains(response, 'Смена самосвала')

    def test_excavator_work_renders_individual_truck_plan_percent(self):
        loading_shift = EmployeeShift.objects.get(employee=self.operator, equipment=self.excavator)
        opened_at = loading_shift.opened_at
        group = EquipmentPlanGroup.objects.create(
            name='Самосвалы БелАЗ карточка',
            code='belaz-excavator-card-test',
            calculation_mode=PlanCalculationMode.VOLUME,
            plan_value='100.00',
            is_active=True,
            active_from=production_work_date(),
        )
        group.equipment.add(self.truck)
        assign_shift_plan_snapshot(self.truck_shift)
        self.truck_shift.refresh_from_db()
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            loading_shift=loading_shift,
            unloading_shift=self.truck_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3='49.40',
            status=TripStatus.COMPLETED,
            completed_at=opened_at,
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        first_card = response.context['truck_cards'][0]
        self.assertEqual(first_card['number'], '21')
        self.assertEqual(first_card['plan_percent'], 49)
        self.assertEqual(first_card['plan_status'], PlanAssignmentStatus.ASSIGNED)
        self.assertEqual(first_card['plan_status_key'], 'low')
        self.assertContains(response, 'data-plan-percent="49"')
        self.assertContains(response, 'data-plan-status="assigned"')
        self.assertContains(response, 'data-plan-progress-status="low"')
        self.assertContains(response, '--eo-truck-progress: 49%;')
        self.assertContains(response, 'data-plan-loop-percent="49"')
        self.assertContains(response, 'data-plan-completed-loops="0"')

    def test_excavator_truck_plan_without_open_shift_keeps_completed_trips_in_period(self):
        loading_shift = EmployeeShift.objects.get(employee=self.operator, equipment=self.excavator)
        work_date = production_work_date_for_shift(loading_shift.opened_at, loading_shift.shift_type)
        start, _ = assigned_shift_open_bounds(work_date, loading_shift.shift_type)
        self.truck_shift.opened_at = start
        self.truck_shift.shift_type = loading_shift.shift_type
        self.truck_shift.closed_at = start + timedelta(hours=4)
        self.truck_shift.save(update_fields=['opened_at', 'shift_type', 'closed_at'])
        old_shift = EmployeeShift.objects.create(
            employee=self.driver, equipment=self.truck, shift_type=loading_shift.shift_type,
            opened_at=start - timedelta(days=1), closed_at=start - timedelta(hours=12),
        )
        plan = ShiftPlan.objects.create(date=work_date, shift_type=loading_shift.shift_type)
        EquipmentShiftPlan.objects.create(
            shift_plan=plan, equipment=self.truck, calculation_mode=PlanCalculationMode.VOLUME,
            plan_volume_m3='100.00',
        )
        for status, volume, excavator, unloading_shift in [
            (TripStatus.COMPLETED, '20.00', self.excavator, self.truck_shift),
            (TripStatus.COMPLETED, '15.00', self.other_excavator, self.truck_shift),
            (TripStatus.COMPLETED, '60.00', self.excavator, old_shift),
            (TripStatus.CANCELLED, '70.00', self.excavator, self.truck_shift),
            (TripStatus.LOADED_WAITING_UNLOAD, '40.00', self.excavator, self.truck_shift),
        ]:
            Trip.objects.create(
                excavator=excavator, truck=self.truck, driver=self.driver,
                loading_shift=loading_shift, unloading_shift=unloading_shift,
                rock_type=self.rock, dump_point=self.dump_point, volume_m3=volume, status=status,
                loaded_at=start + timedelta(hours=1),
            )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        card = next(card for card in response.context['truck_cards'] if card['number'] == '21')
        self.assertEqual(card['plan_percent'], 35)
        self.assertEqual(card['plan_value'], Decimal('100.00'))

    def test_truck_plan_percent_matches_dispatcher_driver_and_excavator(self):
        loading_shift = EmployeeShift.objects.get(employee=self.operator, equipment=self.excavator)
        group = EquipmentPlanGroup.objects.create(
            name='Самосвалы БелАЗ единый процент',
            code='belaz-unified-truck-percent-test',
            calculation_mode=PlanCalculationMode.TRIPS,
            plan_value='20.00',
            is_active=True,
            active_from=production_work_date(),
        )
        group.equipment.add(self.truck)
        assign_shift_plan_snapshot(self.truck_shift)
        self.truck_shift.refresh_from_db()
        for index in range(12):
            Trip.objects.create(
                excavator=self.excavator,
                truck=self.truck,
                excavator_operator=self.operator,
                driver=self.driver,
                loading_shift=loading_shift,
                unloading_shift=self.truck_shift,
                rock_type=self.rock,
                dump_point=self.dump_point,
                actual_dump_point=self.dump_point,
                volume_m3='49.40',
                status=TripStatus.COMPLETED,
                completed_at=loading_shift.opened_at + timedelta(minutes=index),
            )

        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Диспетчер')
        dispatcher_access = EmployeeAccess.objects.create(
            employee=dispatcher,
            role=dispatcher_role,
            access_code='500000',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        dispatcher_client = Client()
        dispatcher_session = dispatcher_client.session
        dispatcher_session['employee_access_id'] = dispatcher_access.id
        dispatcher_session.save()
        dispatcher_response = dispatcher_client.get(reverse('dispatcher_control'))

        driver_client = Client()
        driver_session = driver_client.session
        driver_session['employee_access_id'] = self.driver_access.id
        driver_session.save()
        driver_response = driver_client.get(reverse('driver_shift'))
        excavator_response = self.client.get(reverse('excavator_work'))

        self.assertEqual(dispatcher_response.status_code, 200)
        self.assertContains(dispatcher_response, f'data-equipment-id="{self.truck.id}"')
        self.assertContains(dispatcher_response, f'data-equipment-name="{self.truck.garage_number}"')
        self.assertContains(dispatcher_response, 'data-plan-percent="60"')
        self.assertContains(dispatcher_response, 'data-plan-loop-percent="60"')
        self.assertContains(dispatcher_response, 'data-plan-completed-loops="0"')
        self.assertContains(dispatcher_response, '--tile-progress: 60%;')
        self.assertEqual(driver_response.status_code, 200)
        self.assertContains(driver_response, '--driver-progress: 60;')
        self.assertContains(driver_response, 'data-driver-loop-progress="60"')
        self.assertContains(driver_response, 'data-driver-completed-loops="0"')
        self.assertContains(driver_response, '<span class="driver-work-percent">60%</span>', html=False)
        self.assertEqual(excavator_response.status_code, 200)
        first_card = excavator_response.context['truck_cards'][0]
        self.assertEqual(first_card['number'], '21')
        self.assertEqual(first_card['plan_percent'], 60)
        self.assertContains(excavator_response, 'data-plan-percent="60"')
        self.assertContains(excavator_response, 'data-plan-loop-percent="60"')
        self.assertContains(excavator_response, 'data-plan-completed-loops="0"')
        self.assertContains(excavator_response, '--eo-truck-progress: 60%;')

    def test_truck_plan_overrun_cycle_matches_dispatcher_driver_and_excavator(self):
        loading_shift = EmployeeShift.objects.get(employee=self.operator, equipment=self.excavator)
        group = EquipmentPlanGroup.objects.create(
            name='Самосвалы БелАЗ единый цикл перевыполнения',
            code='belaz-unified-overrun-cycle-test',
            calculation_mode=PlanCalculationMode.TRIPS,
            plan_value='8.00',
            is_active=True,
            active_from=production_work_date(),
        )
        group.equipment.add(self.truck)
        assign_shift_plan_snapshot(self.truck_shift)
        self.truck_shift.refresh_from_db()
        for index in range(10):
            Trip.objects.create(
                excavator=self.excavator,
                truck=self.truck,
                excavator_operator=self.operator,
                driver=self.driver,
                loading_shift=loading_shift,
                unloading_shift=self.truck_shift,
                rock_type=self.rock,
                dump_point=self.dump_point,
                actual_dump_point=self.dump_point,
                volume_m3='49.40',
                status=TripStatus.COMPLETED,
                completed_at=loading_shift.opened_at + timedelta(minutes=index),
            )

        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Диспетчер')
        dispatcher_access = EmployeeAccess.objects.create(
            employee=dispatcher,
            role=dispatcher_role,
            access_code='500001',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        dispatcher_client = Client()
        dispatcher_session = dispatcher_client.session
        dispatcher_session['employee_access_id'] = dispatcher_access.id
        dispatcher_session.save()
        dispatcher_response = dispatcher_client.get(reverse('dispatcher_control'))

        driver_client = Client()
        driver_session = driver_client.session
        driver_session['employee_access_id'] = self.driver_access.id
        driver_session.save()
        driver_response = driver_client.get(reverse('driver_shift'))
        excavator_response = self.client.get(reverse('excavator_work'))

        self.assertEqual(dispatcher_response.status_code, 200)
        self.assertContains(dispatcher_response, 'data-plan-percent="125"')
        self.assertContains(dispatcher_response, 'data-plan-loop-percent="25"')
        self.assertContains(dispatcher_response, 'data-plan-completed-loops="1"')
        self.assertContains(dispatcher_response, 'data-plan-progress-phase="amber"')
        self.assertContains(dispatcher_response, '--tile-progress: 25%;')
        self.assertContains(dispatcher_response, '×1', html=False)
        self.assertEqual(driver_response.status_code, 200)
        self.assertContains(driver_response, '--driver-progress: 125;')
        self.assertContains(driver_response, '--driver-progress-capped: 100;')
        self.assertContains(driver_response, '--driver-over-progress: 25;')
        self.assertContains(driver_response, 'data-driver-loop-progress="25"')
        self.assertContains(driver_response, 'data-driver-completed-loops="1"')
        self.assertContains(driver_response, 'data-plan-progress-phase="amber"')
        self.assertContains(driver_response, '<span class="driver-work-percent">25%</span>', html=False)
        self.assertContains(driver_response, '×1', html=False)
        self.assertEqual(excavator_response.status_code, 200)
        first_card = excavator_response.context['truck_cards'][0]
        self.assertEqual(first_card['plan_percent'], 125)
        self.assertEqual(first_card['plan_visual']['loop_progress'], 25)
        self.assertEqual(first_card['plan_visual']['completed_loops'], 1)
        self.assertContains(excavator_response, 'data-plan-percent="125"')
        self.assertContains(excavator_response, 'data-plan-loop-percent="25"')
        self.assertContains(excavator_response, 'data-plan-completed-loops="1"')
        self.assertContains(excavator_response, 'data-plan-progress-phase="amber"')
        self.assertContains(excavator_response, '--eo-truck-progress: 25%;')
        self.assertContains(excavator_response, '×1', html=False)

    def test_excavator_work_renders_face_settings_from_server_references(self):
        second_dump = DumpPoint.objects.create(name='Отвал')
        second_rock = self.create_configured_rock(name='Окисленная руда')
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=second_rock,
            work_dump_point=self.dump_point,
            loading_horizon='125',
            loading_block='4',
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<option value="{self.rock.id}"', html=False)
        self.assertContains(response, f'<option value="{second_rock.id}" selected', html=False)
        self.assertContains(response, f'data-eo-dump-select="{self.dump_point.id}"')
        self.assertContains(response, f'data-eo-dump-select="{second_dump.id}"')
        self.assertContains(response, f'data-eo-dump-target="{self.dump_point.id}"')
        self.assertNotContains(response, f'data-eo-dump-target="{second_dump.id}"')
        self.assertEqual([card['point'].id for card in response.context['dump_cards']], [self.dump_point.id])
        self.assertEqual(
            {card['point'].id for card in response.context['dump_choice_cards']},
            {self.dump_point.id, second_dump.id},
        )

    def test_excavator_work_hides_rock_without_capacity_for_assigned_truck_model(self):
        incomplete_rock = RockType.objects.create(
            name='Порода без кубатуры',
            density='2.4000',
            loosening_factor='1.4000',
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<option value="{self.rock.id}"', html=False)
        self.assertNotContains(response, f'<option value="{incomplete_rock.id}"', html=False)

    def test_excavator_work_hides_rock_without_loosening_factor(self):
        incomplete_rock = RockType.objects.create(
            name='Порода без коэффициента разрыхления',
            density='2.4000',
        )
        TruckCapacityRule.objects.create(
            equipment_model=self.truck_model,
            rock_type=incomplete_rock,
            volume_m3='49.40',
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<option value="{self.rock.id}"', html=False)
        self.assertNotContains(response, f'<option value="{incomplete_rock.id}"', html=False)

    def test_excavator_work_hides_complete_noncanonical_rock(self):
        obsolete_rock = RockType.objects.create(
            name='Руда',
            density='2.6000',
            loosening_factor='1.5000',
        )
        TruckCapacityRule.objects.create(
            equipment_model=self.truck_model,
            rock_type=obsolete_rock,
            volume_m3='49.40',
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<option value="{self.rock.id}"', html=False)
        self.assertNotContains(response, f'<option value="{obsolete_rock.id}"', html=False)

    def test_excavator_work_settings_reject_incomplete_rock_reference(self):
        incomplete_rock = RockType.objects.create(
            name='Порода без кубатуры',
            density='2.4000',
            loosening_factor='1.4000',
        )

        response = self.client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({
                'client_action_id': 'settings-incomplete-rock',
                'rock_type_id': incomplete_rock.id,
                'dump_point_ids': [self.dump_point.id],
                'loading_horizon': '75',
                'loading_block': '52',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'rock_reference_incomplete')
        self.assertIn(
            'не настроены плотность, коэффициент разрыхления или кубатура',
            response.json()['error'],
        )
        self.assertFalse(
            ExcavatorPlacement.objects.filter(
                excavator=self.excavator,
                work_rock_type=incomplete_rock,
            ).exists()
        )

    def test_excavator_work_settings_save_selected_reference_values(self):
        second_dump = DumpPoint.objects.create(name='Отвал')
        second_rock = self.create_configured_rock()
        placement = ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            transport_distance_km='5.75',
        )
        ExcavatorDumpPointSetting.objects.create(
            placement=placement,
            dump_point=self.dump_point,
            transport_distance_km='5.75',
            position=0,
        )
        ExcavatorDumpPointSetting.objects.create(
            placement=placement,
            dump_point=second_dump,
            transport_distance_km='3.20',
            position=1,
        )

        response = self.client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({
                'client_action_id': 'settings-1',
                'rock_type_id': second_rock.id,
                'dump_point_ids': [second_dump.id, self.dump_point.id],
                'destinations': [
                    {'dump_point_id': second_dump.id, 'transport_distance_km': '99'},
                    {'dump_point_id': self.dump_point.id, 'transport_distance_km': '88'},
                ],
                'loading_horizon': '75a',
                'loading_block': '52-1',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode('utf-8'))
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['work_context_changed'])
        self.assertFalse(payload['face_position_changed'])
        self.assertEqual(payload['active_downtime_reason'], '')
        self.assertEqual(payload['rock_type_id'], second_rock.id)
        self.assertEqual(payload['dump_point_ids'], [second_dump.id, self.dump_point.id])
        self.assertEqual(payload['loading_horizon'], '75')
        self.assertEqual(payload['loading_block'], '521')
        placement.refresh_from_db()
        self.assertEqual(placement.work_rock_type, second_rock)
        self.assertEqual(placement.work_dump_point, second_dump)
        self.assertEqual(placement.loading_horizon, '75')
        self.assertEqual(placement.loading_block, '521')
        self.assertEqual(placement.transport_distance_km, Decimal('3.20'))
        self.assertEqual(
            list(
                placement.dump_point_settings
                .order_by('position')
                .values_list('dump_point_id', 'transport_distance_km')
            ),
            [
                (second_dump.id, Decimal('3.20')),
                (self.dump_point.id, Decimal('5.75')),
            ],
        )
        self.assertTrue(
            OperationalStateEvent.objects.filter(
                event_type='equipment_changed',
                object_type='Equipment',
                object_id=str(self.excavator.id),
                payload__action='excavator_work_settings',
            ).exists()
        )

        screen = self.client.get(reverse('excavator_work'))
        self.assertEqual(screen.status_code, 200)
        self.assertEqual([card['point'].id for card in screen.context['dump_cards']], [second_dump.id, self.dump_point.id])
        self.assertEqual(screen.context['default_rock'], second_rock.id)
        self.assertEqual(screen.context['face_horizon'], '75')
        self.assertEqual(screen.context['face_block'], '521')
        self.assertContains(screen, f'data-eo-dump-target="{second_dump.id}"')
        self.assertContains(screen, f'data-eo-dump-target="{self.dump_point.id}"')
        self.assertContains(screen, f'value="{second_rock.id}" selected')
        self.assertNotContains(screen, 'mobile-face__destination-distance')
        self.assertNotContains(screen, 'mobile-face__destination-row')
        self.assertNotContains(screen, 'aria-label="Плечо до точки')

        self.assertFalse(DowntimeEvent.objects.filter(equipment=self.excavator, ended_at__isnull=True).exists())

    def test_excavator_work_settings_same_context_does_not_restart_transfer(self):
        settings = {
            'rock_type_id': self.rock.id,
            'dump_point_ids': [self.dump_point.id],
            'loading_horizon': '75',
            'loading_block': '52',
        }
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            loading_horizon='75',
            loading_block='52',
            work_context_updated_at=timezone.now(),
        )
        transfer_reason = DowntimeReason.objects.get(name='Перегон экскаватора')
        transfer_started_at = timezone.now() - timedelta(minutes=2)
        transfer = DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=transfer_reason,
            started_at=transfer_started_at,
        )

        response = self.client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({'client_action_id': 'settings-same', **settings}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload['work_context_changed'])
        self.assertFalse(payload['face_position_changed'])
        self.assertEqual(payload['active_downtime_reason'], '')
        transfer.refresh_from_db()
        self.assertIsNone(transfer.ended_at)
        self.assertEqual(transfer.started_at, transfer_started_at)
        self.assertEqual(DowntimeEvent.objects.filter(equipment=self.excavator, ended_at__isnull=True).count(), 1)

    def test_excavator_work_settings_rock_and_dump_changes_preserve_manual_downtime(self):
        second_dump = DumpPoint.objects.create(name='Отвал')
        second_rock = self.create_configured_rock()
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            loading_horizon='75',
            loading_block='52',
            work_context_updated_at=timezone.now(),
        )
        manual_reason = DowntimeReason.objects.create(name='Ремонт рабочего оборудования')
        manual_event = DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=manual_reason,
            started_at=timezone.now() - timedelta(minutes=3),
        )

        response = self.client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({
                'client_action_id': 'settings-rock-dump-only',
                'rock_type_id': second_rock.id,
                'dump_point_ids': [second_dump.id, self.dump_point.id],
                'loading_horizon': '75',
                'loading_block': '52',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['work_context_changed'])
        self.assertFalse(payload['face_position_changed'])
        self.assertEqual(payload['active_downtime_reason'], '')
        manual_event.refresh_from_db()
        self.assertIsNone(manual_event.ended_at)
        self.assertFalse(
            DowntimeEvent.objects.filter(
                equipment=self.excavator,
                reason__name='Перегон экскаватора',
                ended_at__isnull=True,
            ).exists()
        )

    def test_excavator_work_settings_horizon_or_block_change_starts_transfer(self):
        placement = ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            loading_horizon='75',
            loading_block='52',
            work_context_updated_at=timezone.now(),
        )
        changes = (
            ('horizon', '76', '52'),
            ('block', '76', '53'),
        )

        for label, horizon, block in changes:
            with self.subTest(position=label):
                DowntimeEvent.objects.filter(equipment=self.excavator).delete()
                response = self.client.post(
                    reverse('excavator_work_settings'),
                    data=json.dumps({
                        'client_action_id': f'settings-{label}',
                        'rock_type_id': self.rock.id,
                        'dump_point_ids': [self.dump_point.id],
                        'loading_horizon': horizon,
                        'loading_block': block,
                    }),
                    content_type='application/json',
                )

                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertTrue(payload['work_context_changed'])
                self.assertTrue(payload['face_position_changed'])
                self.assertEqual(payload['active_downtime_reason'], 'Перегон экскаватора')
                transfer = DowntimeEvent.objects.get(equipment=self.excavator, ended_at__isnull=True)
                self.assertEqual(transfer.reason.name, 'Перегон экскаватора')
                self.assertEqual(transfer.employee, self.operator)
                placement.refresh_from_db()

    def test_excavator_work_settings_uses_persisted_position_not_stale_session(self):
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            loading_horizon='75',
            loading_block='52',
            work_context_updated_at=timezone.now(),
        )
        session = self.client.session
        session['excavator_work_settings'] = {
            str(self.excavator.id): {
                'rock_type_id': self.rock.id,
                'dump_point_ids': [self.dump_point.id],
                'loading_horizon': '76',
                'loading_block': '52',
            }
        }
        session.save()

        response = self.client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({
                'client_action_id': 'settings-stale-session',
                'rock_type_id': self.rock.id,
                'dump_point_ids': [self.dump_point.id],
                'loading_horizon': '76',
                'loading_block': '52',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['work_context_changed'])
        self.assertTrue(payload['face_position_changed'])
        self.assertEqual(payload['active_downtime_reason'], 'Перегон экскаватора')

    def test_excavator_work_settings_does_not_infer_move_from_blank_or_leading_zero(self):
        placement = ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            loading_horizon='075',
            loading_block='052',
            work_context_updated_at=timezone.now(),
        )

        for label, previous_horizon, next_horizon in (
            ('leading-zero', '075', '75'),
            ('clear', '75', ''),
            ('establish', '', '76'),
        ):
            with self.subTest(transition=label):
                DowntimeEvent.objects.filter(equipment=self.excavator).delete()
                placement.loading_horizon = previous_horizon
                placement.loading_block = '052'
                placement.save(update_fields=['loading_horizon', 'loading_block'])
                response = self.client.post(
                    reverse('excavator_work_settings'),
                    data=json.dumps({
                        'client_action_id': f'settings-{label}',
                        'rock_type_id': self.rock.id,
                        'dump_point_ids': [self.dump_point.id],
                        'loading_horizon': next_horizon,
                        'loading_block': '52',
                    }),
                    content_type='application/json',
                )

                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload['work_context_changed'], label != 'leading-zero')
                self.assertFalse(payload['face_position_changed'])
                self.assertEqual(payload['active_downtime_reason'], '')
                self.assertFalse(DowntimeEvent.objects.filter(equipment=self.excavator).exists())

    def test_excavator_work_settings_rejects_inactive_reference_values(self):
        inactive_dump = DumpPoint.objects.create(name='Закрытая точка', is_active=False)

        response = self.client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({
                'client_action_id': 'settings-bad',
                'rock_type_id': self.rock.id,
                'dump_point_ids': [inactive_dump.id],
                'loading_horizon': '75',
                'loading_block': '52',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(OperationalStateEvent.objects.filter(payload__action='excavator_work_settings').count(), 0)

    def test_excavator_shift_action_closes_open_shift_with_meter_values(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk,
                'client_action_id': 'shift-close-1',
                'fuel': '88',
                'mileage': '1234',
                'engine_hours': '1208',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode('utf-8'))
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['action'], 'excavator_shift_closed')
        self.assertFalse(payload['shift_open'])
        shift.refresh_from_db()
        self.assertIsNotNone(shift.closed_at)
        self.assertEqual(str(shift.end_fuel), '88.00')
        self.assertIsNone(shift.end_mileage)
        self.assertEqual(str(shift.end_engine_hours), '1208.00')
        self.assertTrue(
            OperationalStateEvent.objects.filter(
                event_type='shift_changed',
                object_type='EmployeeShift',
                object_id=str(shift.id),
            ).exists()
        )

    def test_excavator_shift_close_marks_unfinished_loaded_trips_as_carryover(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            volume_m3='40.00',
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk,
                'client_action_id': 'shift-close-carryover',
                'fuel': '88',
                'mileage': '1234',
                'engine_hours': '1208',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        trip.refresh_from_db()
        self.assertTrue(trip.is_carryover)

        unloading_shift = self.truck_shift
        finalize_trip_unloaded(trip, driver=self.driver, unloading_shift=unloading_shift)
        trip.refresh_from_db()
        self.assertTrue(trip.is_carryover)

    def test_handover_credits_completed_trip_to_the_loading_driver_not_the_unloader(self):
        # Дневной водитель грузится, не разгружается и закрывает смену; сменщик
        # получает самосвал гружёным и разгружает его. Рейс обязан остаться за
        # тем, кто грузил, — а не перейти на того, кто нажал «разгрузка».
        loading_driver = self.driver
        self.truck_shift.closed_at = timezone.now()
        self.truck_shift.save(update_fields=['closed_at'])
        handover_driver, _, handover_shift = self.create_registered_driver_shift(
            self.truck, full_name='Сидоров С.С.', access_code='200001',
        )
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            driver=loading_driver,
            loading_shift=self.truck_shift,
            excavator_operator=self.operator,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            volume_m3='40.00',
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )

        finalize_trip_unloaded(trip, driver=handover_driver, unloading_shift=handover_shift)

        trip.refresh_from_db()
        self.assertEqual(trip.driver_id, loading_driver.id)
        self.assertEqual(trip.unloading_shift_id, handover_shift.id)

    def test_excavator_suspicious_close_requires_confirmation_without_mutation(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk,
                'client_action_id': 'excavator-suspicious-close',
                'fuel_percent': '80',
                'engine_hours': '1199',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 422)
        payload = response.json()
        self.assertTrue(payload['confirmation_required'])
        self.assertTrue(payload['confirmation_token'])
        self.assertEqual(
            [warning['code'] for warning in payload['warnings']],
            ['engine_hours_decreased'],
        )
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertIsNone(shift.end_fuel)
        self.assertFalse(ShiftClientAction.objects.filter(client_action_id='excavator-suspicious-close').exists())
        self.assertFalse(ExcavatorShiftReadingConfirmation.objects.exists())

    def test_excavator_confirmed_suspicious_close_persists_exact_values_and_audit_once(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        payload = {
            'action': 'close',
            'shift_id': shift.pk,
            'client_action_id': 'excavator-confirmed-close',
            'fuel_percent': '120',
            'engine_hours': '1213',
        }
        review = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        self.assertEqual(review.status_code, 422)
        review_payload = review.json()
        self.assertEqual(
            [warning['code'] for warning in review_payload['warnings']],
            ['fuel_above_capacity', 'engine_hours_delta_high'],
        )

        payload['confirmation_token'] = review_payload['confirmation_token']
        confirmed = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        repeated = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(confirmed.status_code, 200)
        self.assertTrue(confirmed.json()['anomalous_readings_confirmed'])
        self.assertEqual(repeated.status_code, 200)
        self.assertTrue(repeated.json()['deduplicated'])
        shift.refresh_from_db()
        self.assertIsNotNone(shift.closed_at)
        self.assertEqual(shift.end_fuel, Decimal('8400'))
        self.assertEqual(shift.end_engine_hours, Decimal('1213'))
        audit = ExcavatorShiftReadingConfirmation.objects.get(shift=shift)
        self.assertEqual(audit.employee, self.operator)
        self.assertEqual(audit.equipment, self.excavator)
        self.assertEqual(audit.submitted_fuel_percent, Decimal('120'))
        self.assertEqual(audit.fuel_capacity_l, Decimal('7000'))
        self.assertEqual(audit.end_fuel, Decimal('8400'))
        self.assertEqual(
            [warning['code'] for warning in audit.warnings],
            ['fuel_above_capacity', 'engine_hours_delta_high'],
        )
        self.assertEqual(ShiftClientAction.objects.filter(client_action_id='excavator-confirmed-close').count(), 1)

    def test_excavator_confirmation_rejects_changed_tampered_and_expired_context(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        payload = {
            'action': 'close',
            'shift_id': shift.pk,
            'client_action_id': 'excavator-token-rejection',
            'fuel_percent': '80',
            'engine_hours': '1213',
        }
        review = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        token = review.json()['confirmation_token']

        for label, changes in (
            ('changed-hours', {'engine_hours': '1214', 'confirmation_token': token}),
            ('tampered', {'confirmation_token': f'{token}x'}),
        ):
            with self.subTest(label=label):
                attempt = self.client.post(
                    reverse('excavator_shift_action'),
                    data=json.dumps({**payload, **changes}),
                    content_type='application/json',
                )
                self.assertEqual(attempt.status_code, 422)
                self.assertFalse(attempt.json()['confirmation_required'])

        with override_settings(EXCAVATOR_SHIFT_CLOSE_CONFIRMATION_MAX_AGE_SECONDS=-1):
            expired = self.client.post(
                reverse('excavator_shift_action'),
                data=json.dumps({**payload, 'confirmation_token': token}),
                content_type='application/json',
            )
        self.assertEqual(expired.status_code, 422)
        self.assertEqual(expired.json()['code'], 'confirmation_expired')
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertFalse(ShiftClientAction.objects.filter(client_action_id='excavator-token-rejection').exists())

    def test_excavator_close_keeps_malformed_values_hard_and_rejects_stale_shift(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        for label, field, value in (
            ('blank', 'engine_hours', ''),
            ('negative', 'engine_hours', '-1'),
            ('fractional', 'engine_hours', '1200.5'),
            ('not-number', 'fuel_percent', 'abc'),
            ('negative-fuel', 'fuel_percent', '-1'),
            ('fractional-fuel', 'fuel_percent', '10.5'),
            ('too-large-hours', 'engine_hours', '100000000'),
            ('too-large-fuel', 'fuel_percent', '100000000'),
            ('derived-too-large-fuel', 'fuel_percent', '2000000'),
        ):
            with self.subTest(label=label):
                payload = {
                    'action': 'close',
                    'shift_id': shift.pk,
                    'client_action_id': f'excavator-hard-{label}',
                    'fuel_percent': '80',
                    'engine_hours': '1201',
                }
                payload[field] = value
                response = self.client.post(
                    reverse('excavator_shift_action'),
                    data=json.dumps(payload),
                    content_type='application/json',
                )
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()['confirmation_required'])

        stale = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk + 1000,
                'client_action_id': 'excavator-stale-shift',
                'fuel_percent': '80',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()['code'], 'shift_context_changed')
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_excavator_close_requires_exact_shift_context(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'client_action_id': 'excavator-missing-shift-context',
                'fuel_percent': '80',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'shift_context_required')
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertFalse(
            ShiftClientAction.objects.filter(
                client_action_id='excavator-missing-shift-context',
            ).exists()
        )

        for label, invalid_shift_id in (
            ('text', 'abc'),
            ('negative', '-1'),
            ('overflow', '9223372036854775808'),
        ):
            with self.subTest(label=label):
                malformed = self.client.post(
                    reverse('excavator_shift_action'),
                    data=json.dumps({
                        'action': 'close',
                        'shift_id': invalid_shift_id,
                        'client_action_id': f'excavator-invalid-shift-{label}',
                        'fuel_percent': '80',
                        'engine_hours': '1201',
                    }),
                    content_type='application/json',
                )
                self.assertEqual(malformed.status_code, 400)
                self.assertEqual(malformed.json()['code'], 'invalid_shift_context')
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_excavator_close_rejects_non_excavator_shift_even_with_forged_workplace(self):
        EmployeeShift.objects.filter(
            employee=self.operator,
            closed_at__isnull=True,
        ).update(closed_at=timezone.now())
        forged_shift = EmployeeShift.objects.create(
            employee=self.operator,
            equipment=self.other_truck,
            shift_type='day',
            workplace_code='excavator_operator',
            start_fuel='100',
            start_mileage='500',
            start_engine_hours='1200',
            opened_at=timezone.now(),
            opened_by=self.operator,
        )

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': forged_shift.pk,
                'client_action_id': 'excavator-forged-truck-shift',
                'fuel_percent': '80',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'shift_context_changed')
        forged_shift.refresh_from_db()
        self.assertIsNone(forged_shift.closed_at)
        self.assertIsNone(forged_shift.end_fuel)
        self.assertIsNone(forged_shift.end_engine_hours)

    def test_excavator_close_with_missing_start_hours_is_confirmable(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        shift.start_engine_hours = None
        shift.save(update_fields=['start_engine_hours'])
        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk,
                'client_action_id': 'excavator-missing-start-hours',
                'fuel_percent': '80',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            [warning['code'] for warning in response.json()['warnings']],
            ['engine_hours_start_missing'],
        )
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_excavator_close_boundary_values_do_not_require_confirmation(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk,
                'client_action_id': 'excavator-boundary-close',
                'fuel_percent': '100',
                'engine_hours': '1212',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['anomalous_readings_confirmed'])
        shift.refresh_from_db()
        self.assertEqual(shift.end_fuel, Decimal('7000'))
        self.assertEqual(shift.end_engine_hours, Decimal('1212'))
        self.assertFalse(ExcavatorShiftReadingConfirmation.objects.exists())

    def test_excavator_uses_reference_tank_capacity_for_garage_number_five(self):
        self.excavator.garage_number = '5'
        self.excavator.save(update_fields=['garage_number'])
        self.excavator_model.fuel_capacity_limit_l = 5300
        self.excavator_model.save(update_fields=['fuel_capacity_limit_l'])
        EmployeeShift.objects.filter(
            employee=self.operator,
            closed_at__isnull=True,
        ).update(closed_at=timezone.now())

        screen = self.client.get(reverse('excavator_work'))
        self.assertEqual(screen.status_code, 200)
        self.assertEqual(screen.context['shift_fuel_limit'], Decimal('5300'))
        self.assertContains(screen, 'Бак 5300 л')
        self.assertContains(screen, 'data-eo-fuel-capacity="5300"')

        opened = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'open',
                'client_action_id': 'reference-tank-open',
                'fuel_percent': '50',
                'engine_hours': '1200',
            }),
            content_type='application/json',
        )
        self.assertEqual(opened.status_code, 200)
        shift = EmployeeShift.objects.get(pk=opened.json()['shift_id'])
        self.assertEqual(shift.start_fuel, Decimal('2650'))

        closed = self.client.post(
            reverse('offline_events_sync'),
            data=json.dumps({
                'format_version': 1,
                'role_code': 'excavator_operator',
                'device_id': 'reference-tank-device',
                'events': [{
                    'event_id': 'reference-tank-close',
                    'event_type': 'excavator.shift.closed',
                    'format_version': 1,
                    'sequence': 1,
                    'occurred_at': timezone.now().isoformat(),
                    'shift_id': shift.pk,
                    'equipment_id': self.excavator.pk,
                    'payload': {'fuel_percent': '40', 'fuel': '2120', 'engine_hours': '1208'},
                }],
            }),
            content_type='application/json',
        )
        self.assertEqual(closed.status_code, 200)
        result = closed.json()['results'][0]
        self.assertEqual(result['status'], 'accepted', result)
        shift.refresh_from_db()
        self.assertEqual(shift.end_fuel, Decimal('2120'))

    def test_excavator_open_still_rejects_fuel_above_100_percent(self):
        EmployeeShift.objects.filter(
            employee=self.operator,
            closed_at__isnull=True,
        ).update(closed_at=timezone.now())
        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'open',
                'client_action_id': 'excavator-open-over-capacity',
                'fuel_percent': '101',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('fuel', response.json()['field_errors'])
        self.assertFalse(EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).exists())

    def test_excavator_close_rejects_unconfigured_fuel_capacity(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        self.excavator_model.fuel_capacity_limit_l = 0
        self.excavator_model.save(update_fields=['fuel_capacity_limit_l'])
        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk,
                'client_action_id': 'excavator-no-fuel-capacity',
                'fuel_percent': '80',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'fuel_capacity_not_configured')
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_excavator_close_rejects_foreign_client_action_id(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        ShiftClientAction.objects.create(
            action_type='excavator_shift_closed',
            client_action_id='foreign-excavator-close-action',
            employee=self.driver,
            shift=self.truck_shift,
            response_payload={'ok': True, 'shift_id': self.truck_shift.pk},
        )
        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': shift.pk,
                'client_action_id': 'foreign-excavator-close-action',
                'fuel_percent': '80',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'client_action_conflict')
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_excavator_shift_summary_uses_exact_open_shift_and_dump_count_uses_current_face(self):
        current_shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        previous_shift = EmployeeShift.objects.create(
            employee=self.operator,
            shift_type='day',
            equipment=self.excavator,
            opened_at=current_shift.opened_at - timedelta(hours=8),
            closed_at=current_shift.opened_at - timedelta(minutes=1),
            opened_by=self.operator,
            closed_by=self.operator,
        )
        ExcavatorPlacement.objects.create(
            excavator=self.excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=self.rock,
            work_dump_point=self.dump_point,
            loading_horizon='75',
            loading_block='52',
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.other_truck,
            excavator_operator=self.operator,
            loading_shift=previous_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3='90.00',
            loading_horizon='75',
            loading_block='52',
            status=TripStatus.COMPLETED,
            completed_at=timezone.now(),
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=current_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3='40.00',
            loading_horizon='75',
            loading_block='52',
            status=TripStatus.COMPLETED,
            completed_at=timezone.now(),
        )
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.other_truck,
            excavator_operator=self.operator,
            loading_shift=current_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            volume_m3='60.00',
            loading_horizon='90',
            loading_block='60',
            status=TripStatus.COMPLETED,
            completed_at=timezone.now(),
        )
        pending_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='31')
        Trip.objects.create(
            excavator=self.excavator,
            truck=pending_truck,
            excavator_operator=self.operator,
            loading_shift=current_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            volume_m3='30.00',
            loading_horizon='75',
            loading_block='52',
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        fallback_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='32')
        Trip.objects.create(
            excavator=self.excavator,
            truck=fallback_truck,
            excavator_operator=self.operator,
            loading_shift=current_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            actual_dump_point=None,
            volume_m3='20.00',
            loading_horizon='75',
            loading_block='52',
            status=TripStatus.COMPLETED,
            completed_at=timezone.now(),
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['shift_fact_value'], '150 м³')
        self.assertEqual(response.context['shift_fact_meta'], '4 маш.')
        dump_card = next(card for card in response.context['dump_cards'] if card['point'] == self.dump_point)
        self.assertEqual(dump_card['completed_count'], 3)
        projection = response.context['offline_shift_projection']
        groups = projection['dump_groups']
        self.assertCountEqual(
            [pk for group in groups for pk in group['trip_ids']], projection['source_trip_ids'],
        )
        self.assertCountEqual([
            (g['dump_point_id'], g['rock_type_id'], g['loading_point'], g['loading_horizon'],
             g['loading_block'], len(g['trip_ids'])) for g in groups
        ], [
            (self.dump_point.pk, self.rock.pk, '', '75', '52', 3),
            (self.dump_point.pk, self.rock.pk, '', '90', '60', 1),
        ])

    def test_excavator_shift_action_opens_shift_when_none_is_open(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())
        group = EquipmentPlanGroup.objects.create(
            name='Экскаваторы 4000 endpoint',
            code='excavators-4000-open-test',
            calculation_mode=PlanCalculationMode.VOLUME,
            plan_value='4200.00',
            is_active=True,
            active_from=production_work_date(),
        )
        group.equipment.add(self.excavator)

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'open',
                'client_action_id': 'shift-open-1',
                'excavator_id': self.excavator.id,
                'fuel': '90',
                'mileage': '0',
                'engine_hours': '1210',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode('utf-8'))
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['action'], 'excavator_shift_opened')
        self.assertTrue(payload['shift_open'])
        shift = EmployeeShift.objects.get(id=payload['shift_id'])
        self.assertEqual(shift.employee, self.operator)
        self.assertEqual(shift.equipment, self.excavator)
        self.assertEqual(str(shift.start_fuel), '90.00')
        self.assertIsNone(shift.start_mileage)
        self.assertEqual(str(shift.start_engine_hours), '1210.00')
        self.assertEqual(shift.plan_status, PlanAssignmentStatus.ASSIGNED)
        self.assertEqual(shift.plan_group_name, 'Экскаваторы 4000 endpoint')
        self.assertEqual(shift.plan_calculation_mode, PlanCalculationMode.VOLUME)
        self.assertEqual(str(shift.plan_value), '4200.00')
        self.assertEqual(payload['plan_status'], 'assigned')
        self.assertEqual(payload['calculation_mode'], 'volume_m3')
        self.assertEqual(payload['plan_value'], '4200.00')

    def test_excavator_guided_start_is_bound_to_the_new_shift_and_survives_reload(self):
        old_shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        self.assertContains(self.client.get(reverse('excavator_work')), 'data-eo-confirm-face-on-start="false"')
        old_shift.closed_at = timezone.now()
        old_shift.save(update_fields=['closed_at'])
        self.assertContains(self.client.get(reverse('excavator_work')), 'data-eo-active-tab="shift"')

        request_data = {
            'action': 'open',
            'client_action_id': 'excavator-guided-start',
            'confirm_face_on_start': True,
            'fuel': '90',
            'engine_hours': '1210',
        }
        url = reverse('excavator_shift_action')
        response = self.client.post(url, data=request_data, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        shift_id = response.json()['shift_id']
        self.assertTrue(response.json()['confirm_face_on_start'])

        retry = self.client.post(url, data=request_data, content_type='application/json')
        self.assertEqual(retry.json()['shift_id'], shift_id)
        self.assertTrue(retry.json()['confirm_face_on_start'])

        page = self.client.get(reverse('excavator_work'))
        self.assertContains(page, 'data-eo-active-tab="face"')
        self.assertContains(page, 'data-eo-confirm-face-on-start="true"')
        self.assertContains(page, 'data-eo-downtime-available="true"')

        stale = self.client.post(
            reverse('excavator_work_settings'),
            data={'shift_id': old_shift.id},
            content_type='application/json',
        )
        self.assertEqual(stale.status_code, 409)

    def test_excavator_shift_open_inherits_previous_equipment_meter_values_when_blank(self):
        previous_shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        previous_shift.end_fuel = '6160.00'
        previous_shift.end_mileage = '1234.00'
        previous_shift.end_engine_hours = '1208.25'
        previous_shift.closed_at = timezone.now()
        previous_shift.closed_by = self.operator
        previous_shift.save(update_fields=[
            'end_fuel',
            'end_mileage',
            'end_engine_hours',
            'closed_at',
            'closed_by',
        ])

        screen = self.client.get(reverse('excavator_work'))

        self.assertEqual(screen.status_code, 200)
        self.assertEqual(screen.context['shift_fuel_display'], '88')
        self.assertEqual(screen.context['shift_engine_hours_display'], '1208')

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'open',
                'client_action_id': 'shift-open-inherit-meters',
                'excavator_id': self.excavator.id,
                'fuel_percent': '88',
                'engine_hours': '1208',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        shift = EmployeeShift.objects.get(id=response.json()['shift_id'])
        self.assertEqual(str(shift.start_fuel), '6160.00')
        self.assertIsNone(shift.start_mileage)
        self.assertEqual(str(shift.start_engine_hours), '1208.00')

    def test_excavator_shift_open_requires_fuel_and_engine_hours(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())

        fuel_response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'missing-fuel', 'fuel': '', 'engine_hours': '1200'}),
            content_type='application/json',
        )
        hours_response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'missing-hours', 'fuel': '100', 'engine_hours': ''}),
            content_type='application/json',
        )

        self.assertEqual(fuel_response.status_code, 400)
        self.assertIn('fuel', fuel_response.json()['field_errors'])
        self.assertEqual(hours_response.status_code, 400)
        self.assertIn('engine_hours', hours_response.json()['field_errors'])
        self.assertFalse(EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).exists())

    def test_excavator_shift_respects_model_fuel_limit(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())
        self.excavator_model.fuel_capacity_limit_l = 5000
        self.excavator_model.save(update_fields=['fuel_capacity_limit_l'])

        allowed = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'fuel-5000', 'fuel': '5000', 'engine_hours': '1200'}),
            content_type='application/json',
        )
        self.assertEqual(allowed.status_code, 200)
        EmployeeShift.objects.filter(pk=allowed.json()['shift_id']).update(closed_at=timezone.now())

        rejected = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'fuel-5001', 'fuel': '5000.01', 'engine_hours': '1200'}),
            content_type='application/json',
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn('fuel', rejected.json()['field_errors'])

    def test_excavator_shift_allows_7000_and_blocks_unconfigured_model(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())
        allowed = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'fuel-7000', 'fuel': '7000', 'engine_hours': '1200'}),
            content_type='application/json',
        )
        self.assertEqual(allowed.status_code, 200)
        EmployeeShift.objects.filter(pk=allowed.json()['shift_id']).update(closed_at=timezone.now())

        self.excavator_model.fuel_capacity_limit_l = None
        self.excavator_model.save(update_fields=['fuel_capacity_limit_l'])
        blocked = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'fuel-no-limit', 'fuel': '100', 'engine_hours': '1200'}),
            content_type='application/json',
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()['code'], 'fuel_limit_not_configured')

    def test_excavator_shift_open_saves_handover_correction_audit(self):
        previous = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        previous.end_fuel = '85.00'
        previous.end_engine_hours = '1208.00'
        previous.closed_at = timezone.now()
        previous.save(update_fields=['end_fuel', 'end_engine_hours', 'closed_at'])

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'handover-correction', 'fuel': '90', 'engine_hours': '1209'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        shift = EmployeeShift.objects.get(pk=response.json()['shift_id'])
        corrections = ShiftReadingCorrection.objects.filter(new_shift=shift).order_by('metric')
        self.assertEqual(corrections.count(), 2)
        self.assertEqual({item.metric for item in corrections}, {'fuel', 'engine_hours'})
        self.assertTrue(all(item.previous_shift_id == previous.id for item in corrections))
        self.assertTrue(OperationalStateEvent.objects.filter(
            event_type='excavator_shift_readings_corrected',
            object_id=str(shift.id),
        ).exists())

    def test_excavator_shift_open_without_changed_handover_values_has_no_audit(self):
        previous = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        previous.end_fuel = '85.00'
        previous.end_engine_hours = '1208.00'
        previous.closed_at = timezone.now()
        previous.save(update_fields=['end_fuel', 'end_engine_hours', 'closed_at'])

        response = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'handover-same', 'fuel': '85', 'engine_hours': '1208'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(ShiftReadingCorrection.objects.filter(new_shift_id=response.json()['shift_id']).exists())

    def test_excavator_shift_events_use_specialized_realtime_types(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())
        opened = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'realtime-open', 'fuel': '100', 'engine_hours': '1200'}),
            content_type='application/json',
        )
        closed = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': opened.json()['shift_id'],
                'client_action_id': 'realtime-close',
                'fuel': '100',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )

        self.assertEqual(opened.status_code, 200)
        self.assertEqual(closed.status_code, 200)
        self.assertTrue(OperationalStateEvent.objects.filter(event_type='excavator_shift_opened', object_id=str(opened.json()['shift_id'])).exists())
        self.assertTrue(OperationalStateEvent.objects.filter(event_type='excavator_shift_closed', object_id=str(opened.json()['shift_id'])).exists())

    def test_second_operator_cannot_open_shift_on_busy_excavator(self):
        second_operator = Employee.objects.create(
            full_name='Второй машинист',
            status=Employee.Status.ACTIVE,
        )
        second_access = EmployeeAccess.objects.create(
            employee=second_operator,
            role=self.role,
            access_code='300002',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        EquipmentAssignment.objects.create(
            employee=second_operator,
            role=self.role,
            equipment=self.excavator,
            shift_type='night',
            assigned_by=self.operator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        client = Client()
        session = client.session
        session['employee_access_id'] = second_access.id
        session.save()

        response = client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'open', 'client_action_id': 'busy-excavator', 'fuel': '100', 'engine_hours': '1200'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['error'],
            f'Смена на технике {self.excavator} уже открыта сотрудником {self.operator.full_name}.',
        )
        self.assertFalse(EmployeeShift.objects.filter(employee=second_operator, closed_at__isnull=True).exists())

    def test_excavator_shift_open_and_close_are_idempotent(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())
        open_payload = {'action': 'open', 'client_action_id': 'same-shift-open', 'fuel': '100', 'engine_hours': '1200'}
        first_open = self.client.post(reverse('excavator_shift_action'), data=json.dumps(open_payload), content_type='application/json')
        second_open = self.client.post(reverse('excavator_shift_action'), data=json.dumps(open_payload), content_type='application/json')
        self.assertEqual(first_open.status_code, 200)
        self.assertEqual(second_open.status_code, 200)
        self.assertEqual(first_open.json()['shift_id'], second_open.json()['shift_id'])
        self.assertTrue(second_open.json()['deduplicated'])

        close_payload = {
            'action': 'close',
            'shift_id': first_open.json()['shift_id'],
            'client_action_id': 'same-shift-close',
            'fuel': '110',
            'engine_hours': '1212',
        }
        first_close = self.client.post(reverse('excavator_shift_action'), data=json.dumps(close_payload), content_type='application/json')
        second_close = self.client.post(reverse('excavator_shift_action'), data=json.dumps(close_payload), content_type='application/json')
        self.assertEqual(first_close.status_code, 200)
        self.assertEqual(second_close.status_code, 200)
        self.assertEqual(first_close.json()['shift_id'], second_close.json()['shift_id'])
        self.assertTrue(second_close.json()['deduplicated'])

        changed_readings = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({**close_payload, 'engine_hours': '1211'}),
            content_type='application/json',
        )
        self.assertEqual(changed_readings.status_code, 409)
        self.assertEqual(changed_readings.json()['code'], 'client_action_conflict')

        new_shift = EmployeeShift.objects.create(
            employee=self.operator,
            equipment=self.excavator,
            shift_type='day',
            workplace_code='excavator_operator',
            start_fuel='110',
            start_engine_hours='1212',
            opened_at=timezone.now(),
            opened_by=self.operator,
        )
        changed_shift = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({**close_payload, 'shift_id': new_shift.pk}),
            content_type='application/json',
        )
        self.assertEqual(changed_shift.status_code, 409)
        self.assertEqual(changed_shift.json()['code'], 'client_action_conflict')
        new_shift.refresh_from_db()
        self.assertIsNone(new_shift.closed_at)

        lost_response_retry = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps(close_payload),
            content_type='application/json',
        )
        self.assertEqual(lost_response_retry.status_code, 200)
        self.assertTrue(lost_response_retry.json()['deduplicated'])
        self.assertEqual(lost_response_retry.json()['shift_id'], first_close.json()['shift_id'])
        new_shift.refresh_from_db()
        self.assertIsNone(new_shift.closed_at)
        self.assertEqual(ShiftClientAction.objects.filter(client_action_id__in=['same-shift-open', 'same-shift-close']).count(), 2)

    def test_excavator_shift_toggle_retry_returns_original_action(self):
        EmployeeShift.objects.filter(
            employee=self.operator,
            closed_at__isnull=True,
        ).update(closed_at=timezone.now())
        payload = {
            'action': 'toggle',
            'client_action_id': 'same-shift-toggle',
            'fuel': '100',
            'engine_hours': '1200',
        }

        first = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        second = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(first.json()['shift_open'])
        self.assertTrue(second.json()['shift_open'])
        self.assertEqual(first.json()['shift_id'], second.json()['shift_id'])
        self.assertTrue(second.json()['deduplicated'])
        self.assertEqual(
            ShiftClientAction.objects.filter(
                client_action_id='same-shift-toggle',
            ).count(),
            1,
        )

    def test_excavator_shift_close_validates_engine_hours_and_allows_refuel(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        shift.start_fuel = '100.00'
        shift.start_engine_hours = '1200.00'
        shift.save(update_fields=['start_fuel', 'start_engine_hours'])

        lower = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'close', 'shift_id': shift.pk, 'client_action_id': 'hours-lower', 'fuel': '150', 'engine_hours': '1199.99'}),
            content_type='application/json',
        )
        excessive = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'close', 'shift_id': shift.pk, 'client_action_id': 'hours-high', 'fuel': '150', 'engine_hours': '1212.01'}),
            content_type='application/json',
        )
        allowed = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({'action': 'close', 'shift_id': shift.pk, 'client_action_id': 'hours-12', 'fuel': '150', 'engine_hours': '1212'}),
            content_type='application/json',
        )

        self.assertEqual(lower.status_code, 400)
        self.assertEqual(excessive.status_code, 400)
        self.assertIn('целое число', lower.json()['field_errors']['engine_hours'])
        self.assertIn('целое число', excessive.json()['field_errors']['engine_hours'])
        self.assertEqual(allowed.status_code, 200)
        shift.refresh_from_db()
        self.assertEqual(str(shift.end_fuel), '150.00')
        self.assertEqual(str(shift.end_engine_hours), '1212.00')

    def test_excavator_downtime_reasons_come_from_role_reference_without_limit(self):
        waiting_state = EquipmentState.objects.get(code='waiting')
        created_reasons = []
        for index in range(14):
            created_reasons.append(DowntimeReason.objects.create(
                name=f'Серверная причина простоя {index:02d}',
                short_label=f'П-{index:02d}',
                equipment_type=self.excavator_type if index % 2 else None,
                equipment_state=waiting_state,
                show_for_excavator_operator=True,
                sort_order=500 + index,
            ))
        hidden_reason = DowntimeReason.objects.create(
            name='Скрытая причина для водителя',
            short_label='Скрытая',
            equipment_state=waiting_state,
            show_for_truck_driver=True,
            show_for_excavator_operator=False,
            sort_order=900,
        )
        wrong_type = EquipmentType.objects.create(name='Бульдозер')
        wrong_type_reason = DowntimeReason.objects.create(
            name='Простой другой техники',
            short_label='Не экскаватор',
            equipment_type=wrong_type,
            equipment_state=waiting_state,
            show_for_excavator_operator=True,
            sort_order=901,
        )

        response = self.client.get(reverse('excavator_work'))

        cards = response.context['downtime_reason_cards']
        rendered_ids = {card['reason'].id for card in cards}
        for reason in created_reasons:
            self.assertIn(reason.id, rendered_ids)
            self.assertContains(response, f'data-eo-downtime-reason-id="{reason.id}"')
            self.assertIn('eo-reason-action', excavator_screen_script('excavator-work-runtime-v1.js'))
            self.assertContains(response, f'data-eo-reason-label>{reason.button_label}</span>')
        self.assertNotIn(hidden_reason.id, rendered_ids)
        self.assertNotIn(wrong_type_reason.id, rendered_ids)
        self.assertGreaterEqual(len(cards), len(created_reasons))

    def test_excavator_downtime_reason_uses_button_label_and_equipment_state(self):
        maintenance_state = EquipmentState.objects.get(code='maintenance')
        reason = DowntimeReason.objects.create(
            name='Полное название регламентного обслуживания экскаватора',
            short_label='ТО смены',
            equipment_type=self.excavator_type,
            equipment_state=maintenance_state,
            show_for_excavator_operator=True,
            sort_order=5,
        )

        response = self.client.get(reverse('excavator_work'))

        cards = response.context['downtime_reason_cards']
        card = next(item for item in cards if item['reason'].id == reason.id)
        self.assertEqual(card['name'], 'ТО смены')
        self.assertEqual(card['full_name'], 'Полное название регламентного обслуживания экскаватора')
        self.assertEqual(card['equipment_state_code'], 'maintenance')
        self.assertEqual(card['status_key'], 'orange')
        self.assertContains(response, f'data-eo-downtime-reason-id="{reason.id}"')
        self.assertContains(response, 'data-eo-reason="Полное название регламентного обслуживания экскаватора"')
        self.assertContains(response, 'data-eo-equipment-state="maintenance"')
        self.assertContains(response, 'data-eo-reason-name="ТО смены"')
        self.assertNotContains(response, 'data-eo-instant="true"')
        self.assertContains(response, 'aria-label="Начать простой: ТО смены"')
        self.assertContains(response, 'data-eo-reason-label>ТО смены</span>')

    def test_excavator_downtime_reason_uses_effective_server_semantics_without_local_red_default(self):
        waiting_reason = DowntimeReason.objects.create(
            name='Плановое ожидание маркшейдера',
            short_label='Ожидание',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
            sort_order=6,
        )
        breakdown_reason = DowntimeReason.objects.create(
            name='Поломка гидравлики',
            short_label='Поломка',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
            sort_order=7,
        )

        response = self.client.get(reverse('excavator_work'))

        cards = response.context['downtime_reason_cards']
        cards_by_id = {item['reason'].id: item for item in cards}
        self.assertEqual(cards_by_id[waiting_reason.id]['equipment_state_code'], waiting_reason.effective_equipment_state_code)
        self.assertEqual(cards_by_id[waiting_reason.id]['status_key'], waiting_reason.effective_color_group)
        self.assertEqual(cards_by_id[waiting_reason.id]['equipment_state_code'], 'waiting')
        self.assertEqual(cards_by_id[waiting_reason.id]['status_key'], 'yellow')
        self.assertEqual(cards_by_id[breakdown_reason.id]['equipment_state_code'], 'breakdown')
        self.assertEqual(cards_by_id[breakdown_reason.id]['status_key'], 'red')

    def test_excavator_active_downtime_uses_reason_effective_color_group(self):
        reason = DowntimeReason.objects.create(
            name='Перегон на новый забой',
            short_label='Перегон',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
            sort_order=8,
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=reason,
            started_at=timezone.now() - timedelta(minutes=3),
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.context['active_downtime_state']['code'], reason.effective_equipment_state_code)
        self.assertEqual(response.context['active_downtime_state']['color_group'], reason.effective_color_group)
        self.assertEqual(response.context['active_downtime_state']['code'], 'waiting')
        self.assertEqual(response.context['active_downtime_state']['color_group'], 'yellow')
        self.assertContains(response, 'class="eo-downtime-card mobile-downtime__total status-yellow is-active"')
        self.assertContains(response, 'data-eo-downtime-state="waiting"')
        self.assertContains(response, 'class="eo-reason-action mobile-downtime__reason status-yellow is-selected is-used"')

    def test_excavator_work_shift_button_shows_start_style_without_open_shift(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())

        response = self.client.get(reverse('excavator_work'))

        self.assertContains(response, 'data-eo-shift-action="open"')
        self.assertNotContains(response, 'data-eo-shift-action="close"')
        self.assertContains(response, 'mobile-shift__action--primary')
        self.assertContains(response, '<span data-eo-shift-label data-mobile-shift-label>Начать смену</span>', html=True)
        self.assertNotContains(response, 'mobile-shift__assignment')
        self.assertIn(
            'return isShiftCloseAction() ? shiftHoldMs : 1000;',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn(
            'shiftLabel.textContent = action === "close" ? "Закрываем смену" : "Открываем смену";',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn(
            'showExcavatorNotice("Удерживайте кнопку");',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertNotContains(response, 'shiftLabel.textContent = "Держите";')

        self.assertContains(response, 'data-eo-settings-available="false"')
        self.assertContains(response, 'data-eo-face-settings-available="false"')
        self.assertContains(response, 'data-eo-downtime-available="false"')
        self.assertContains(response, 'data-eo-screen="trucks" data-eo-work-available="false" aria-disabled="true"')
        self.assertContains(response, 'data-eo-face-horizon disabled aria-disabled="true"')
        self.assertContains(response, 'data-eo-face-block disabled aria-disabled="true"')
        self.assertContains(response, 'data-eo-rock-select disabled aria-disabled="true"')
        for card in response.context['dump_choice_cards']:
            self.assertRegex(
                response.content.decode('utf-8'),
                rf'data-eo-dump-select="{card["point"].id}"[^>]*disabled aria-disabled="true"',
            )
        self.assertContains(response, 'mobile-face mobile-work-controls is-shift-inactive')
        self.assertNotContains(response, 'data-eo-face-inactive-notice')
        self.assertIn(
            'showExcavatorNotice("Смена не активна. Сначала начните смену.", { variant: "shift-lock" });',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn('faceScreen.addEventListener("click"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('eventsScreen.addEventListener("click"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn('workScreen.addEventListener("click"', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn(
            'event.target.closest(".eo-dashboard-truck-grid, .eo-dashboard-unload-grid")',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        for card in response.context['truck_cards']:
            self.assertRegex(
                response.content.decode('utf-8'),
                rf'data-eo-truck-card[^>]*data-assignment-id="{card["assignment"].id}"[^>]*data-eo-can-load="0"[^>]*disabled aria-disabled="true"',
            )
        for card in response.context['dump_cards']:
            self.assertRegex(
                response.content.decode('utf-8'),
                rf'data-eo-dump-target="{card["point"].id}"[^>]*disabled aria-disabled="true"',
            )
        for card in response.context['downtime_reason_cards']:
            self.assertRegex(
                response.content.decode('utf-8'),
                rf'data-eo-downtime-reason-id="{card["reason"].id}"[^>]*disabled aria-disabled="true"',
            )
        self.assertContains(response, 'disabled aria-disabled="true" aria-label="Настройки недоступны: сначала начните смену"')
        self.assertContains(response, '<span data-mobile-shift-label>Применить настройки</span>', html=True)
        self.assertContains(response, 'class="mobile-shift-toast" data-eo-notice hidden')
        self.assertNotContains(response, 'data-eo-notice-modal')
        self.assertNotContains(response, 'class="eo-notice-dialog"')

        rejected = self.client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({
                'client_action_id': 'settings-without-shift',
                'rock_type_id': self.rock.id,
                'dump_point_ids': [self.dump_point.id],
                'loading_horizon': '75',
                'loading_block': '52',
            }),
            content_type='application/json',
        )
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()['error'], 'Сначала нужно открыть смену на экскаваторе.')
        self.assertEqual(OperationalStateEvent.objects.filter(payload__action='excavator_work_settings').count(), 0)

        trip_count = Trip.objects.count()
        rejected_load = self.post_truck_loaded(client_action_id='load-without-excavator-shift')
        self.assertEqual(rejected_load.status_code, 409)
        self.assertEqual(rejected_load.json()['error'], 'Сначала нужно открыть смену на экскаваторе.')
        self.assertEqual(Trip.objects.count(), trip_count)

        shared_css = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'mobile-shift-unified-v1.css'
        ).read_text(encoding='utf-8')
        self.assertIn('.mobile-shift-toast[hidden]', shared_css)
        self.assertIn('.mobile-shift-toast {', shared_css)
        self.assertIn('position: fixed;', shared_css)
        self.assertIn('pointer-events: none;', shared_css)
        lock_css = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'mobile-shift-unified-v1.css'
        ).read_text(encoding='utf-8')
        self.assertIn('.mobile-shift-toast.is-shift-lock {', lock_css)
        self.assertIn('inset: 50% auto auto 50%;', lock_css)
        self.assertIn('.eo-screen.is-shift-inactive input:disabled', lock_css)
        self.assertIn('.eo-screen[data-eo-screen="trucks"].is-shift-inactive .eo-dashboard-truck-grid', lock_css)
        downtime_css = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'mobile-downtime-unified-v1.css'
        ).read_text(encoding='utf-8')
        self.assertIn('.mobile-downtime.is-shift-inactive .mobile-downtime__reasons', downtime_css)

    def test_excavator_shift_soft_block_keeps_button_pressable_for_feedback(self):
        EmployeeShift.objects.filter(employee=self.operator, closed_at__isnull=True).update(closed_at=timezone.now())
        self.excavator_model.fuel_capacity_limit_l = None
        self.excavator_model.save(update_fields=['fuel_capacity_limit_l'])

        response = self.client.get(reverse('excavator_work'))
        html = response.content.decode('utf-8')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['shift_action_block_message'],
            'Для этого экскаватора не настроена вместимость топливного бака. '
            'Обратитесь к администратору.',
        )
        shift_marker_index = html.index('data-eo-shift-button')
        shift_tag = html[html.rfind('<button', 0, shift_marker_index):html.index('>', shift_marker_index) + 1]
        self.assertIn('data-eo-shift-action="open"', shift_tag)
        self.assertIn('data-eo-shift-server-blocked="true"', shift_tag)
        self.assertIn(
            'data-eo-shift-block-message="Для этого экскаватора не настроена вместимость топливного бака. '
            'Обратитесь к администратору."',
            shift_tag,
        )
        self.assertIn('aria-disabled="true"', shift_tag)
        self.assertIn(
            'aria-label="Для этого экскаватора не настроена вместимость топливного бака. '
            'Обратитесь к администратору."',
            shift_tag,
        )
        self.assertNotIn(' disabled', shift_tag)
        self.assertContains(response, 'data-mobile-shift-field="fuel_limit"')
        self.assertContains(response, 'mobile-shift__field--reference')
        self.assertContains(
            response,
            '<strong data-eo-shift-fuel-liters>0</strong><em>л</em>',
            html=True,
        )
        self.assertIn('shiftButton.disabled = false;', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertIn(
            'showExcavatorNotice(shiftBlockMessage || "Смена сейчас недоступна.");',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )

        shared_css = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'mobile-shift-unified-v1.css'
        ).read_text(encoding='utf-8')
        self.assertIn('.mobile-shift__field--reference {', shared_css)
        self.assertIn('pointer-events: none;', shared_css)
        self.assertIn('.mobile-shift__action:disabled {', shared_css)
        self.assertIn('opacity: .38;', shared_css)
        self.assertIn('.mobile-shift__action[aria-disabled="true"]:not(:disabled) {', shared_css)
        self.assertIn('opacity: .72;', shared_css)

    def test_excavator_work_tab_is_interactive_only_with_open_shift(self):
        response = self.client.get(reverse('excavator_work'))
        html = response.content.decode('utf-8')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-eo-screen="trucks" data-eo-work-available="true"')

        def button_tag(marker):
            marker_index = html.find(marker)
            self.assertGreaterEqual(marker_index, 0, marker)
            tag_start = html.rfind('<button', 0, marker_index)
            tag_end = html.find('>', marker_index)
            self.assertGreaterEqual(tag_start, 0, marker)
            self.assertGreaterEqual(tag_end, 0, marker)
            return html[tag_start:tag_end + 1]

        truck_tag = button_tag(f'data-truck-id="{self.truck.id}"')
        self.assertIn('data-eo-can-load="1"', truck_tag)
        self.assertIn('draggable="true"', truck_tag)
        self.assertNotIn(' disabled', truck_tag)

        dump_tag = button_tag(f'data-eo-dump-target="{self.dump_point.id}"')
        self.assertNotIn(' disabled', dump_tag)

        EmployeeShift.objects.filter(
            employee=self.operator,
            closed_at__isnull=True,
        ).update(closed_at=timezone.now())
        locked_response = self.client.get(reverse('excavator_work'))
        self.assertContains(
            locked_response,
            'data-eo-screen="trucks" data-eo-work-available="false" aria-disabled="true"',
        )


    def test_excavator_live_release_matches_work_fragment_and_realtime_contract(self):
        import base64
        import hashlib

        page = self.client.get(reverse('excavator_work'))
        manifest = page.context['excavator_live']
        self.assertRegex(manifest['host'], r'^[0-9a-f]{64}$')
        self.assertContains(page, 'id="eo-live-manifest"')
        fragment = self.client.get(reverse('excavator_work'), {'_operational_fragment': 'excavator'}).json()
        self.assertEqual(fragment['excavator_live'], manifest)
        state = self.client.get(reverse('operational_state_version'), {
            'role_app_code': 'excavator_operator', 'include_events': '0',
        }).json()
        self.assertEqual(state['excavator_live_host'], manifest['host'])
        self.assertEqual(state['role_shell_version'], EXCAVATOR_SHELL_VERSION)
        for name in ('js/excavator-work-runtime-v1.js', 'js/excavator-work-screen-v1.js', 'css/excavator-work-v55.css'):
            data = (Path(settings.BASE_DIR) / 'static' / name).read_bytes()
            self.assertEqual(manifest['integrity'][name], 'sha384-' + base64.b64encode(hashlib.sha384(data).digest()).decode())
        self.assertNotIn('js/excavator-field-outbox-v1.js', manifest['integrity'])

    def test_excavator_shell_and_precache_share_one_cache_key(self):
        """Одна версия оболочки во всех активных ресурсах экрана и precache.

        Смешение HTML новой версии с CSS/JS предыдущей уже ломало полевой
        экран: страница обновлялась, а стили и код оставались из прошлой
        оболочки. Проверка держит единый cache key и запрещает случайно
        забытый старый суффикс у активного ресурса.
        """
        shell_version = ROLE_APPS_BY_CODE['excavator_operator'].shell_version
        page = self.client.get(reverse('excavator_work')).content.decode('utf-8')
        worker = self.client.get(reverse('excavator_service_worker')).content.decode('utf-8')
        core_assets = worker.split('const CORE_ASSETS = [', 1)[1].split('];', 1)[0]

        for source_name, source in (('excavator_work', page), ('excavator_sw', worker)):
            found = set(re.findall(r'excavator-mobile-shell-v\d+', source))
            with self.subTest(source=source_name):
                self.assertTrue(found, f'{source_name} не содержит версии оболочки')
                self.assertEqual(found, {shell_version})

        page_assets = set(re.findall(
            r"(/static/[^\"'>\s]+\?v=excavator-mobile-shell-v\d+)", page,
        ))
        self.assertTrue(page_assets, 'На экране нет версионированных ресурсов оболочки')
        for asset_url in sorted(page_assets):
            with self.subTest(asset=asset_url):
                self.assertIn(
                    f'"{asset_url}"',
                    core_assets,
                    f'{asset_url} подключён на экране, но не попал в precache service worker',
                )

    def test_excavator_truck_number_fit_loads_after_shared_label_module(self):
        """Общее правило вмещения подписи подключено раньше связки экрана.

        Связка зовёт EquipmentLabelFit у каждой карточки самосвала. Если общий
        модуль окажется ниже по странице или пропадёт совсем, номер молча
        останется прежнего размера — ровно тот вид, из-за которого «ТЕСТ-1»
        вылезал за края карточки на бою. Порядок здесь и есть работающая часть
        правки, поэтому он закреплён проверкой, а не комментарием.
        """
        page = self.client.get(reverse('excavator_work')).content.decode('utf-8')

        shared = page.find('equipment-label-fit-v1.js')
        glue = page.find('excavator-truck-number-fit-v1.js')

        self.assertNotEqual(shared, -1, 'Общий модуль вмещения подписи не подключён к экрану')
        self.assertNotEqual(glue, -1, 'Связка подгонки номеров самосвалов не подключена к экрану')
        self.assertLess(
            shared,
            glue,
            'Общий модуль обязан идти раньше связки: иначе подгонка не найдёт правило',
        )

    def test_excavator_manifest_is_installable_pwa_manifest(self):
        response = self.client.get(reverse('excavator_manifest'))
        manifest = json.loads(response.content.decode('utf-8'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/manifest+json; charset=utf-8')
        self.assertEqual(manifest['start_url'], reverse('excavator_work'))
        self.assertEqual(manifest['scope'], '/excavator/')
        self.assertEqual(manifest['display'], 'standalone')
        self.assertEqual(manifest['orientation'], 'portrait')
        self.assertIn('icons', manifest)
        self.assertTrue(any(icon.get('sizes') == '192x192' for icon in manifest['icons']))
        self.assertTrue(any(icon.get('sizes') == '512x512' for icon in manifest['icons']))
        self.assertTrue(any(icon.get('purpose') == 'maskable' for icon in manifest['icons']))

    def test_excavator_service_worker_caches_mobile_shell(self):
        response = self.client.get(reverse('excavator_service_worker'))
        script = response.content.decode('utf-8')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/javascript; charset=utf-8')
        self.assertEqual(response['Service-Worker-Allowed'], '/excavator/')
        self.assertIn(EXCAVATOR_SHELL_VERSION, script)
        self.assertIn(
            'const PRIVACY_POLICY_URL = "/company/privacy/?from=role-login";',
            script,
        )
        self.assertRegex(
            script,
            r'const CORE_ASSETS = \[[\s\S]*?PRIVACY_POLICY_URL,',
        )
        core_assets = script.split('const CORE_ASSETS = [', 1)[1].split('];', 1)[0]
        self.assertNotIn('APP_SHELL_URL', core_assets)
        for asset_url in re.findall(r'"(/static/[^"?]+)(?:\?[^"\s]*)?"', core_assets):
            with self.subTest(core_asset=asset_url):
                self.assertIsNotNone(
                    finders.find(asset_url.removeprefix('/static/')),
                    f'Excavator service worker requires missing static asset {asset_url}',
                )
        self.assertIn(
            f'/static/css/app.css?v={STATIC_ASSET_RELEASE}',
            core_assets,
        )
        self.assertIn(
            f'/static/js/realtime-client.js?v={STATIC_ASSET_RELEASE}-{EXCAVATOR_SHELL_VERSION}',
            core_assets,
        )
        self.assertIn('precacheAuthenticatedShell(cache)', script)
        self.assertIn('migratePreviousExcavatorCache(previous)', script)
        excavator_worker = script.split('const APP_CONTRACT_VERSION = "pwa-contract-v1";', 1)[1]
        install_block = excavator_worker.split('self.addEventListener("install"', 1)[1].split(
            'self.addEventListener("activate"', 1,
        )[0]
        self.assertIn('await cache.addAll(CORE_ASSETS.map', install_block)
        self.assertNotIn('.catch(() => undefined)', install_block)
        self.assertIn('if (await precacheAuthenticatedShell(cache)) return;', install_block)
        self.assertIn('if (await migratePreviousExcavatorCache(previous)) return;', install_block)
        self.assertIn('throw new Error("Authenticated excavator shell', install_block)
        self.assertIn('async function isExcavatorShellResponse(response)', script)
        self.assertIn('async function isSafeExcavatorCacheEntry(request, response)', script)
        self.assertIn('excavatorShellStaticDependencies(html)', script)
        self.assertIn('async function hasCompleteExcavatorShell(cache, response)', script)
        self.assertIn('async function cacheExcavatorShellDependencies(cache, html)', script)
        self.assertIn('if (missing.length) await cache.addAll(missing);', script)
        self.assertIn('if (!await cacheExcavatorShellDependencies(cache, shellHtml)) return false;', script)
        self.assertIn('requestUrl.search !== finalUrl.search', script)
        self.assertIn('finalUrl.pathname !== APP_SHELL_URL', script)
        self.assertIn('html.includes("data-eo-shell")', script)
        self.assertIn("data-eo-role-code=", script)
        self.assertIn(
            'networkFirst(request, APP_SHELL_URL, isExcavatorShellResponse)',
            script,
        )
        privacy_branch = script.index('if (url.pathname === PRIVACY_POLICY_PATH)')
        generic_navigation_branch = script.index('if (request.mode === "navigate"')
        self.assertLess(privacy_branch, generic_navigation_branch)
        self.assertIn(
            'networkFirst(request, PRIVACY_POLICY_URL)',
            script[privacy_branch:generic_navigation_branch],
        )
        self.assertIn('"/static/portal/css/portal-shell-v5.css?v=7"', script)
        self.assertIn(reverse('excavator_work'), script)
        self.assertIn(reverse('excavator_manifest'), script)
        self.assertIn('/static/js/realtime-client.js', script)
        self.assertIn('/static/js/role-readonly.js', script)
        self.assertIn('/static/css/app.css', script)
        self.assertIn('/static/css/excavator-work-v55.css', script)
        self.assertIn('/static/css/excavator-work-v55-final.css', script)
        self.assertIn('/static/css/excavator-work-v55-shift.css', script)
        self.assertIn('/static/css/mobile-shift-unified-v1.css', script)
        self.assertIn('/static/css/mobile-face-unified-v1.css', script)
        self.assertIn('/static/css/mobile-downtime-unified-v1.css', script)
        self.assertIn('/static/css/mobile-role-login-v1.css', script)
        self.assertIn('/static/img/start/start-hero-v1.webp', script)
        self.assertIn('/static/img/start/start-hero-v1.jpg', script)
        self.assertIn('/static/js/mobile-shift-unified-v1.js', script)
        self.assertIn('/static/js/mobile-operational-sounds-v1.js', script)
        self.assertIn(
            f'/static/js/excavator-field-outbox-v1.js?v={EXCAVATOR_SHELL_VERSION}',
            script,
        )
        self.assertIn('/static/css/excavator-offline-v1.css?v=1', script)
        self.assertIn('/static/audio/excavator/excavator_truck_assigned.wav', script)
        self.assertIn('/static/audio/excavator/excavator_action_ok.wav', script)
        self.assertIn('/static/audio/excavator/excavator_action_error.wav', script)
        self.assertIn('/static/audio/excavator/excavator_connection_lost.wav', script)
        self.assertIn('/static/audio/excavator/excavator_connection_restored.wav', script)
        self.assertIn('/static/audio/excavator/excavator_shift_start.wav', script)
        self.assertIn('/static/audio/excavator/excavator_shift_end.wav', script)
        self.assertIn('/static/audio/excavator/excavator_assignment_notice.wav', script)
        self.assertIn('/static/audio/excavator/excavator_action_success_notice.wav', script)
        self.assertIn('/static/audio/excavator/excavator_assignment_removed_notice.wav', script)
        self.assertIn('/static/audio/excavator/excavator_shift_notice.wav', script)
        self.assertIn('/static/audio/excavator/excavator_action_failed_notice.wav', script)
        self.assertIn('/static/audio/excavator/excavator_connection_lost_notice.wav', script)
        self.assertIn('/static/audio/excavator/excavator_connection_restored_notice.wav', script)
        self.assertIn('/static/css/native-app-update-v1.css', script)
        self.assertNotIn('ignoreSearch: true', script)
        self.assertIn('networkFirstStatic(request)', script)
        self.assertIn('request.headers.get("X-Requested-With") === "XMLHttpRequest"', script)
        self.assertIn('networkOnly(request)', script)
        self.assertIn('SKIP_WAITING', script)
        self.assertIn('GET_VERSION', script)
        self.assertIn('event.ports && event.ports[0]', script)

    def test_rendered_excavator_shell_dependencies_reopen_offline_after_fresh_install(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is required for the executable service-worker runtime contract.')
        response = self.client.get(reverse('excavator_work'))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        self.assertIn('data-eo-role-code="excavator_operator"', html)
        runtime_test = Path(settings.BASE_DIR) / 'static/js/tests/excavator-service-worker-update-runtime.test.js'
        with tempfile.TemporaryDirectory(prefix='excavator-sw-test-') as temp_dir:
            rendered_shell = Path(temp_dir) / 'rendered-excavator-work.html'
            rendered_shell.write_text(html, encoding='utf-8')
            environment = os.environ.copy()
            environment['EXCAVATOR_RENDERED_SHELL_PATH'] = str(rendered_shell)
            completed = subprocess.run(
                [
                    node,
                    '--test',
                    '--test-name-pattern=fresh authenticated rendered shell',
                    str(runtime_test),
                ],
                text=True,
                encoding='utf-8',
                cwd=settings.BASE_DIR,
                env=environment,
                capture_output=True,
                timeout=30,
                check=False,
            )
        self.assertEqual(
            completed.returncode,
            0,
            completed.stdout + '\n' + completed.stderr,
        )

    def test_excavator_shift_keyboard_overlays_stable_layout(self):
        response = self.client.get(reverse('excavator_work'))
        runtime = excavator_screen_script('excavator-work-runtime-v1.js')

        self.assertEqual(response.status_code, 200)
        self.assertIn('function syncExcavatorKeyboardState(metrics)', runtime)
        self.assertIn('[data-eo-face-horizon], [data-eo-face-block]', runtime)
        self.assertIn('shell.dataset.eoImeOpen = "true"', runtime)
        self.assertIn('delete shell.dataset.eoImeOpen', runtime)
        self.assertLess(
            runtime.index('syncExcavatorKeyboardState(metrics);'),
            runtime.index('metrics.height < 320'),
        )
        self.assertIn('excavatorStableViewportHeight : metrics.height', runtime)

        css_path = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'mobile-shift-unified-v1.css'
        )
        css = css_path.read_text(encoding='utf-8')
        self.assertIn('position: absolute !important;', css)
        self.assertNotIn('data-mobile-shift-ime-open', css)
        self.assertNotIn('.eo-shell[data-eo-ime-open="true"] .mobile-shift__actions', css)

    def test_excavator_face_uses_downtime_field_sizes_and_scrollable_destinations(self):
        response = self.client.get(reverse('excavator_work'))
        html = response.content.decode('utf-8')

        self.assertEqual(response.status_code, 200)
        self.assertIn('class="eo-screen mobile-work-screen mobile-face mobile-work-controls"', html)
        self.assertIn('class="mobile-shift__titlebar mobile-face__titlebar"', html)
        self.assertEqual(html.count('mobile-shift__field mobile-face__setting'), 4)
        self.assertIn('class="mobile-shift__actions mobile-face__actions"', html)
        self.assertIn('mobile-shift__action--primary mobile-face__apply', html)
        self.assertIn('inputmode="numeric" pattern="[0-9]*" name="loading_horizon"', html)
        self.assertIn('inputmode="numeric" pattern="[0-9]*" name="loading_block"', html)
        screen = excavator_screen_script('excavator-work-screen-v1.js')
        self.assertIn('applySettings.addEventListener("click"', screen)
        self.assertNotIn('registerHoldAction(applySettings', screen)
        self.assertNotIn('data-eo-apply-settings data-eo-instant="true"', html)
        self.assertNotIn('class="eo-face-form"', html)
        self.assertNotIn('class="eo-large-field"', html)
        self.assertNotIn('class="eo-unload-grid eo-unload-grid-settings"', html)
        dump_marker = f'data-eo-dump-select="{self.dump_point.id}"'
        dump_marker_index = html.index(dump_marker)
        dump_tag = html[html.rfind('<button', 0, dump_marker_index):html.index('>', dump_marker_index) + 1]
        self.assertIn('status-gray is-selected is-dump-pending', dump_tag)
        self.assertIn('data-eo-dump-persisted="false"', dump_tag)
        self.assertIn('aria-label="Дробилка. Будет добавлена после применения."', dump_tag)
        self.assertNotIn('is-dump-applied', dump_tag)
        self.assertIn('? "applied"', screen)
        self.assertIn('? "pending-add"', screen)
        self.assertIn('? "pending-remove"', screen)
        self.assertIn('button.classList.toggle("is-dump-applied", state === "applied");', screen)
        self.assertIn('button.classList.toggle("is-dump-pending", state === "pending-add");', screen)
        self.assertIn('button.classList.toggle("is-dump-pending-remove", state === "pending-remove");', screen)
        self.assertIn('replacePersistedDumpPointIds(ids);', screen)

        css_path = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'mobile-face-unified-v1.css'
        )
        css = css_path.read_text(encoding='utf-8')
        self.assertIn('grid-template-columns: repeat(2, minmax(0, 1fr))', css)
        self.assertIn('grid-template-rows: repeat(2, var(--mobile-face-setting-h))', css)
        self.assertIn('grid-template-columns: auto minmax(0, 1fr)', css)
        self.assertIn('mobile-face__setting--rock', html)
        self.assertIn('.mobile-face .mobile-face__setting--rock', css)
        self.assertIn('grid-column: 1 / -1', css)
        self.assertIn('font-size: clamp(14px, min(4vw, 3.4cqh), 19px)', css)
        self.assertIn('hyphens: auto', css)
        self.assertIn('grid-auto-rows: var(--mobile-face-option-h)', css)
        self.assertIn('block-size: var(--mobile-face-option-h)', css)
        self.assertIn('overflow-y: auto;', css)
        self.assertIn('touch-action: pan-y;', css)
        self.assertIn('data-eo-face-scroll="destinations"', html)
        self.assertIn('grid-template-columns: minmax(0, .42fr) minmax(0, .58fr)', css)
        self.assertIn('white-space: normal !important;', css)
        self.assertIn('appearance: none;', css)
        self.assertIn('text-align-last: right;', css)
        self.assertIn('.mobile-shift__metric-value::after', css)
        self.assertIn('.mobile-face__actions.mobile-shift__actions', css)
        self.assertIn('overflow: hidden !important', css)
        self.assertIn('.mobile-face .mobile-face__destination.eo-unload-card.is-dump-applied {', css)
        self.assertIn('border-color: #67e854 !important;', css)
        self.assertIn('background: rgba(17, 62, 24, .52) !important;', css)
        self.assertIn('.mobile-face .mobile-face__destination.eo-unload-card.is-dump-pending {', css)
        self.assertIn('border-color: #ffd52a !important;', css)
        self.assertIn('background: rgba(72, 55, 2, .56) !important;', css)
        self.assertIn('.mobile-face .mobile-face__destination.eo-unload-card.is-dump-pending-remove {', css)

        shared_css_path = css_path.with_name('mobile-shift-unified-v1.css')
        shared_css = shared_css_path.read_text(encoding='utf-8')
        self.assertIn('--ms-standard-field-h:', shared_css)
        legacy_css = css_path.with_name('excavator-work-v55-shift.css').read_text(encoding='utf-8')
        self.assertNotIn('data-eo-screen="face"', legacy_css)
        self.assertNotIn('.eo-face-form', legacy_css)
        self.assertNotIn('.eo-large-field', legacy_css)
        self.assertNotIn('.eo-unload-grid-settings', legacy_css)
        self.assertNotIn('--eo-mobile-downtime-h', legacy_css)
        self.assertIn(
            'min-block-size: 0 !important;\n'
            '    min-height: 0 !important;\n'
            '    block-size: 100% !important;\n'
            '    height: 100% !important;',
            legacy_css,
        )
        work_tabs_css = css_path.with_name('mobile-downtime-unified-v1.css').read_text(encoding='utf-8')
        self.assertIn('.eo-screen.mobile-work-screen[data-eo-screen]', work_tabs_css)
        self.assertIn('container-type: size;', work_tabs_css)

    def test_excavator_shift_uses_shared_driver_visual_rhythm_without_layout_overlap(self):
        legacy_css_path = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'excavator-work-v55-shift.css'
        )
        shared_css_path = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'mobile-shift-unified-v1.css'
        )
        shared_js_path = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'js'
            / 'mobile-shift-unified-v1.js'
        )
        legacy_css = legacy_css_path.read_text(encoding='utf-8')
        css = shared_css_path.read_text(encoding='utf-8')
        javascript = shared_js_path.read_text(encoding='utf-8')

        self.assertIn('overflow: hidden !important;', css)
        self.assertNotIn('overflow-y: auto', css)
        self.assertIn('grid-template-rows: minmax(0, 1.24fr) minmax(0, .76fr);', css)
        self.assertIn('grid-template-rows: repeat(3, minmax(0, 1fr))', css)
        self.assertIn('grid-template-rows: repeat(2, minmax(0, 1fr))', css)
        self.assertIn('grid-template-columns: repeat(2, minmax(0, 1fr));', css)
        self.assertIn('grid-template-columns: minmax(0, 1fr) minmax(92px, 31%);', css)
        self.assertIn('inline-size: var(--mobile-shift-hold);', css)
        self.assertIn('.mobile-shift-nav-item .mobile-shift-nav-icon', css)
        self.assertIn('flex: 0 0 26px !important;', css)
        self.assertIn('flex-direction: column !important;', css)
        self.assertIn('gap: 5px !important;', css)
        self.assertIn('font-size: 12px !important;', css)
        self.assertIn('line-height: 16px !important;', css)
        self.assertIn(
            'body.driver-mobile-screen:has(.mobile-shift) .mm-mobile-bottom-nav > .mm-mobile-nav-item',
            css,
        )
        self.assertIn('block-size: 100% !important;', css)
        self.assertIn('min-block-size: 0 !important;', css)
        self.assertIn('display: none !important;', css)
        self.assertIn(
            '.driver-shell[data-active-tab="shift"] [data-driver-tab-panel="shift"].is-active .mobile-shift',
            css,
        )
        self.assertIn(
            '.eo-shell[data-eo-active-tab="shift"] .mobile-shift:not([hidden])',
            css,
        )
        self.assertIn('position: absolute !important;', css)
        self.assertNotIn('data-mobile-shift-ime-open', css)
        self.assertNotIn('@media (width: 390px)', css)
        self.assertNotIn('@media (height: 844px)', css)
        self.assertNotIn('data-eo-ime-open="true"', legacy_css)
        self.assertIn('function bindFieldNavigation(component)', javascript)
        self.assertIn('input.setAttribute("inputmode", "numeric")', javascript)
        self.assertIn('input.setAttribute("step", "1")', javascript)
        self.assertNotIn('bindKeyboardState', javascript)
        self.assertIn('input.setAttribute("enterkeyhint", isLast ? "done" : "next")', javascript)
        self.assertIn('event.inputType === "insertLineBreak"', javascript)
        self.assertIn('component.addEventListener("keyup"', javascript)
        self.assertNotIn('input.addEventListener("keyup"', javascript)
        self.assertNotIn('input.addEventListener("change"', javascript)
        self.assertIn('window.Capacitor.Plugins.NativeKeyboard', javascript)
        self.assertIn('keyboard.hide()', javascript)
        self.assertIn('.mobile-shift__action.is-keyboard-target', css)
        self.assertIn('[data-driver-shift-open-button], [data-driver-shift-close-button], [data-eo-shift-button]', javascript)

        partial_path = (
            Path(__file__).resolve().parents[1]
            / 'templates'
            / 'includes'
            / 'mobile_shift_screen.html'
        )
        partial = partial_path.read_text(encoding='utf-8')
        self.assertIn('data-mobile-shift-role="{{ mobile_shift_role }}"', partial)
        self.assertIn('data-mobile-shift-field="mileage"', partial)
        self.assertNotIn('Проверить показания', partial)
        self.assertNotIn('mobile-shift__assignment', partial)

    def test_excavator_work_shows_timed_pending_assignment_from_free(self):
        pending_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='77')
        self.create_registered_driver_shift(
            pending_truck,
            full_name='Водитель 77',
            access_code='200077',
        )
        pending = HaulAssignment.objects.create(
            truck=pending_truck,
            excavator=self.excavator,
            assigned_by=self.operator,
            action=HaulAssignmentAction.ASSIGN,
            status=AssignmentStatus.PENDING,
            effective_at=timezone.now() + timedelta(minutes=5),
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([card['number'] for card in response.context['truck_cards']], ['21', '77'])
        cards_by_number = {card['number']: card for card in response.context['truck_cards']}
        self.assertEqual(cards_by_number['21']['equipment_state_code'], 'assigned')
        self.assertEqual(cards_by_number['21']['status_key'], 'blue')
        self.assertEqual(cards_by_number['21']['status_label'], 'Назначена')
        self.assertTrue(cards_by_number['21']['can_drag'])
        self.assertTrue(cards_by_number['21']['can_load'])
        self.assertEqual(cards_by_number['77']['assignment'].id, pending.id)
        self.assertEqual(cards_by_number['77']['transfer']['kind'], 'from_free')
        self.assertEqual(cards_by_number['77']['transfer']['route_label'], 'Назначается')
        self.assertEqual(cards_by_number['77']['transfer']['deadline'], pending.effective_at)
        self.assertContains(response, 'data-eo-transfer-countdown')
        self.assertContains(response, 'Назначается')

    def test_excavator_work_marks_complex_truck_without_driver_assignment(self):
        no_shift_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='78')
        HaulAssignment.objects.create(
            truck=no_shift_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        cards_by_number = {card['number']: card for card in response.context['truck_cards']}
        self.assertEqual(cards_by_number['78']['equipment_state_code'], 'no_driver')
        self.assertEqual(cards_by_number['78']['status_key'], 'yellow')
        self.assertEqual(cards_by_number['78']['status_label'], 'Нет водителя')
        self.assertFalse(cards_by_number['78']['can_load'])
        self.assertFalse(cards_by_number['78']['can_drag'])
        self.assertFalse(cards_by_number['78']['is_inactive'])
        self.assertTrue(cards_by_number['78']['is_load_blocked'])
        self.assertEqual(cards_by_number['78']['load_block_reason_code'], 'no_driver')
        self.assertEqual(cards_by_number['78']['load_block_reason_label'], 'Водитель не назначен')
        self.assertContains(response, 'data-eo-equipment-state="no_driver"')
        self.assertContains(response, 'data-eo-can-load="0"')
        self.assertContains(response, 'data-eo-load-block-reason-code="no_driver"')

    def test_excavator_work_marks_driver_assignment_without_open_shift_as_waiting_for_shift(self):
        waiting_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='79')
        driver, _, shift = self.create_registered_driver_shift(
            waiting_truck,
            full_name='Водитель 79',
            access_code='200079',
        )
        shift.closed_at = timezone.now()
        shift.save(update_fields=['closed_at'])
        self.create_driver_assignment(waiting_truck, driver=driver, shift=shift)
        HaulAssignment.objects.create(
            truck=waiting_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        cards_by_number = {card['number']: card for card in response.context['truck_cards']}
        self.assertEqual(cards_by_number['79']['equipment_state_code'], 'waiting_for_shift')
        self.assertEqual(cards_by_number['79']['status_key'], 'blue')
        self.assertEqual(cards_by_number['79']['status_label'], 'Ожидает смену')
        self.assertFalse(cards_by_number['79']['can_load'])
        self.assertFalse(cards_by_number['79']['can_drag'])
        self.assertFalse(cards_by_number['79']['is_inactive'])
        self.assertTrue(cards_by_number['79']['is_load_blocked'])
        self.assertFalse(cards_by_number['79']['driver_shift_started'])
        self.assertEqual(cards_by_number['79']['load_block_reason_code'], 'driver_shift_not_started')
        self.assertEqual(cards_by_number['79']['load_block_reason_label'], 'Смена водителя не начата')
        self.assertContains(response, 'data-eo-equipment-state="waiting_for_shift"')
        self.assertContains(response, 'data-eo-can-load="0"')
        self.assertContains(response, 'data-eo-load-block-reason-code="driver_shift_not_started"')

    def test_excavator_work_marks_active_trip_truck_as_waiting_unload_state(self):
        active_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.ACTIVE,
            loading_horizon='12',
            loading_block='1',
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        first_card = response.context['truck_cards'][0]
        self.assertEqual(first_card['number'], str(self.truck.garage_number))
        self.assertEqual(first_card['equipment_state_code'], 'loaded_waiting_unload')
        self.assertEqual(first_card['status_key'], 'green')
        self.assertEqual(first_card['status_label'], 'На разгрузку')
        self.assertEqual(first_card['target_label'], str(active_trip.dump_point))
        self.assertTrue(first_card['is_locked'])
        self.assertFalse(first_card['can_drag'])
        self.assertContains(response, 'class="eo-truck-card eo-dashboard-truck-card status-green is-inactive"')
        self.assertContains(response, 'draggable="false"')
        self.assertContains(response, 'data-eo-equipment-state="loaded_waiting_unload"')
        self.assertContains(response, 'data-eo-truck-inactive="1"')

    def test_excavator_work_locks_truck_with_open_trip_on_other_excavator(self):
        active_trip = Trip.objects.create(
            excavator=self.other_excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loading_horizon='12',
            loading_block='1',
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_trips_count'], 0)
        first_card = response.context['truck_cards'][0]
        self.assertEqual(first_card['number'], str(self.truck.garage_number))
        self.assertEqual(first_card['equipment_state_code'], 'loaded_waiting_unload')
        self.assertEqual(first_card['status_key'], 'green')
        self.assertEqual(first_card['target_label'], str(active_trip.dump_point))
        self.assertTrue(first_card['is_locked'])
        self.assertFalse(first_card['can_drag'])
        self.assertContains(response, 'data-eo-truck-inactive="1"')

    def test_excavator_work_marks_loaded_truck_as_waiting_unload_state(self):
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            rock_type=self.rock,
            dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
            loading_horizon='12',
            loading_block='1',
        )

        response = self.client.get(reverse('excavator_work'))

        first_card = response.context['truck_cards'][0]
        self.assertEqual(first_card['equipment_state_code'], 'loaded_waiting_unload')
        self.assertEqual(first_card['status_key'], 'green')
        self.assertEqual(first_card['status_label'], 'На разгрузку')
        self.assertTrue(first_card['is_locked'])
        self.assertFalse(first_card['can_drag'])
        self.assertContains(response, 'data-eo-equipment-state="loaded_waiting_unload"')

    def test_excavator_work_rejects_trip_for_pending_assignment(self):
        pending_truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='88')
        self.create_registered_driver_shift(
            pending_truck,
            full_name='Водитель 88',
            access_code='200088',
        )
        pending_assignment = HaulAssignment.objects.create(
            truck=pending_truck,
            excavator=self.excavator,
            status=AssignmentStatus.PENDING,
        )

        response = self.client.post(
            reverse('excavator_work'),
            data={
                'assignment': pending_assignment.id,
                'rock_type': self.rock.id,
                'dump_point': self.dump_point.id,
                'loading_horizon': '125',
                'loading_block': '4',
            },
        )

        self.assertEqual(response.status_code, 200)
        pending_assignment.refresh_from_db()
        self.assertEqual(pending_assignment.status, AssignmentStatus.PENDING)
        self.assertIsNone(pending_assignment.accepted_at)
        self.assertFalse(Trip.objects.filter(truck=pending_truck).exists())

    def test_excavator_work_marks_last_sent_dump_point(self):
        second_dump = DumpPoint.objects.create(name='Рудный склад')
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=shift,
            rock_type=self.rock,
            dump_point=second_dump,
            assigned_dump_point=second_dump,
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        session = self.client.session
        session['excavator_work_settings'] = {
            str(self.excavator.id): {
                'rock_type_id': self.rock.id,
                'dump_point_ids': [self.dump_point.id, second_dump.id],
                'loading_horizon': '125',
                'loading_block': '4',
            },
        }
        session.save()

        response = self.client.get(reverse('excavator_work'))

        last_sent_cards = [card for card in response.context['dump_cards'] if card['is_last_sent']]
        self.assertEqual([card['point'].id for card in last_sent_cards], [second_dump.id])
        self.assertIn('is-last-dump', excavator_screen_script('excavator-work-screen-v1.js'))

    def test_excavator_dump_queue_marks_newest_open_trip_for_direct_swipe_return(self):
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        older_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            loading_shift=shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        newest_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.other_truck,
            excavator_operator=self.operator,
            loading_shift=shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )

        response = self.client.get(reverse('excavator_work'))

        dump_card = next(card for card in response.context['dump_cards'] if card['point'].id == self.dump_point.id)
        self.assertEqual(
            [truck['trip_id'] for truck in dump_card['pending_trucks']],
            [newest_trip.id, older_trip.id],
        )
        self.assertEqual(
            [truck['is_last_sent'] for truck in dump_card['pending_trucks']],
            [True, False],
        )
        self.assertContains(response, 'data-eo-has-pending-trucks="true"')
        html = response.content.decode('utf-8')
        self.assertEqual(len(re.findall(r'<b[^>]*data-eo-last-sent-truck="true"[^>]*>', html)), 1)
        self.assertEqual(len(re.findall(r'<b[^>]*data-eo-last-sent-truck="false"[^>]*>', html)), 1)
        self.assertContains(response, 'excavator-dump-return-swipe-v1.js')
        self.assertIn(
            'function isDumpReturnSwipe',
            excavator_screen_script('excavator-dump-return-swipe-v1.js'),
        )
        # Возврат самосвала теперь вызывается модулем свайпа через onReturn,
        # а не напрямую из обработчика в шаблоне.
        self.assertIn(
            'function returnLastTruckFromDump(dumpTarget)',
            excavator_screen_script('excavator-work-screen-v1.js'),
        )
        self.assertIn('onReturn: returnLastTruckFromDump', excavator_screen_script('excavator-work-screen-v1.js'))

    def post_truck_loaded(
        self, *, client_action_id='load-1', truck=None, dump_point=None,
        rock=None, assignment=None, manual_control=None,
    ):
        payload = {
            'client_action_id': client_action_id,
            'truck_id': (truck or self.truck).id,
            'excavator_id': self.excavator.id,
            'dump_point_id': (dump_point or self.dump_point).id,
            'rock_type': (rock or self.rock).id,
            'loading_horizon': '125',
            'loading_block': '4',
        }
        if assignment is not None:
            payload['assignment_id'] = assignment.id
        if manual_control is not None:
            payload['manual_control'] = manual_control
        return self.client.post(
            reverse('excavator_truck_loaded'),
            data=json.dumps(payload),
            content_type='application/json',
        )

    def create_other_excavator_client(self):
        operator = Employee.objects.create(
            full_name='Машинист нового комплекса',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        access = EmployeeAccess.objects.create(
            employee=operator,
            role=self.role,
            access_code='300013',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        shift = EmployeeShift.objects.create(
            employee=operator,
            shift_type='day',
            workplace_code='excavator_operator',
            equipment=self.other_excavator,
            opened_at=timezone.now(),
            opened_by=operator,
        )
        EquipmentAssignment.objects.create(
            employee=operator,
            role=self.role,
            equipment=self.other_excavator,
            shift_type='day',
            assigned_by=operator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        client = Client()
        session = client.session
        session['employee_access_id'] = access.id
        session.save()
        return client, operator, shift

    def apply_reassignment_to_other_excavator(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, created = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        self.assertTrue(created)
        applied = apply_pending_haul_assignment(pending.id)
        self.assertEqual(applied.id, pending.id)
        previous.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(previous.status, AssignmentStatus.CANCELLED)
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        return previous, pending

    def test_driver_accept_finishes_the_transfer_at_the_tap(self):
        # Решение 233 (02.10.2026) по решению 136: «ПРИНЯТЬ» = «Перейти сейчас».
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        driver_client = Client()
        driver_session = driver_client.session
        driver_session['employee_access_id'] = self.driver_access.id
        driver_session.save()

        accepted = driver_client.post(
            reverse('driver_accept_assignment', args=[pending.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(accepted.json()['ok'])
        self.assertFalse(accepted.json()['transfer_pending'])
        self.assertTrue(accepted.json()['applied'])
        pending.refresh_from_db()
        previous.refresh_from_db()
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        self.assertEqual(pending.effective_at, pending.accepted_at)
        self.assertEqual(previous.ended_at, pending.accepted_at)
        self.assertFalse(
            HaulAssignmentHandoff.objects.filter(
                truck=self.truck,
                source_assignment=previous,
                target_assignment=pending,
                status=HaulAssignmentHandoffStatus.OPEN,
            ).exists()
        )

    def test_driver_accept_applies_from_free_assignment_at_the_tap(self):
        free_truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            garage_number='79',
        )
        _driver, access, _shift = self.create_registered_driver_shift(
            free_truck,
            full_name='Водитель 79',
            access_code='200079',
        )
        pending, created = schedule_haul_assignment(
            truck=free_truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        self.assertTrue(created)
        deadline = pending.effective_at
        driver_client = Client()
        session = driver_client.session
        session['employee_access_id'] = access.id
        session.save()

        accepted = driver_client.post(
            reverse('driver_accept_assignment', args=[pending.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(accepted.status_code, 200)
        self.assertFalse(accepted.json()['transition_pending'])
        pending.refresh_from_db()
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        self.assertLess(pending.effective_at, deadline)
        self.assertEqual(pending.effective_at, pending.accepted_at)

    def test_driver_accept_applies_release_at_the_tap(self):
        pending, created = schedule_haul_release(
            truck=self.truck,
            assigned_by=self.operator,
        )
        self.assertTrue(created)
        deadline = pending.effective_at
        driver_client = Client()
        session = driver_client.session
        session['employee_access_id'] = self.driver_access.id
        session.save()

        accepted = driver_client.post(
            reverse('driver_accept_assignment', args=[pending.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(accepted.status_code, 200)
        self.assertFalse(accepted.json()['transition_pending'])
        pending.refresh_from_db()
        # Снятие применяется сразу: самосвал освобождён временем нажатия.
        self.assertIsNotNone(pending.ended_at)
        self.assertLess(pending.effective_at, deadline)

    def test_timer_applies_reassignment_and_expires_transfer(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        now = timezone.now()
        pending, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
            now=now - timedelta(minutes=6),
        )

        applied_count = reconcile_due_haul_assignments(now=now)

        self.assertEqual(applied_count, 1)
        pending.refresh_from_db()
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        self.assertTrue(
            HaulAssignmentHandoff.objects.filter(
                truck=self.truck,
                source_assignment=previous,
                target_assignment=pending,
                status=HaulAssignmentHandoffStatus.EXPIRED,
            ).exists()
        )

    def test_source_can_finish_loading_during_transfer_and_card_moves_to_dump(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        current, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        handoff = HaulAssignmentHandoff.objects.get(
            source_assignment=previous,
            target_assignment=current,
            status=HaulAssignmentHandoffStatus.OPEN,
        )

        projected = projected_haul_assignments()
        self.assertEqual(projected[self.truck.id].id, current.id)

        old_screen = self.client.get(reverse('excavator_work'))
        handoff_card = next(
            card for card in old_screen.context['truck_cards']
            if card['assignment'].truck_id == self.truck.id
        )
        self.assertEqual(handoff_card['transfer']['direction'], 'outgoing')
        self.assertEqual(handoff_card['transfer']['target_label'], '13')
        self.assertTrue(handoff_card['can_load'])
        self.assertContains(old_screen, 'is-transfer-outgoing')

        loaded = self.post_truck_loaded(
            client_action_id='old-completes-handoff',
            assignment=previous,
        )
        self.assertEqual(loaded.status_code, 200, loaded.content)
        trip = Trip.objects.get(pk=loaded.json()['trip_id'])
        self.assertEqual(trip.excavator, self.excavator)
        self.assertEqual(trip.excavator_operator, self.operator)
        handoff.refresh_from_db()
        self.assertEqual(handoff.status, HaulAssignmentHandoffStatus.OPEN)
        current.refresh_from_db()
        previous.refresh_from_db()
        self.assertEqual(current.status, AssignmentStatus.PENDING)
        self.assertEqual(previous.status, AssignmentStatus.ACCEPTED)
        event = OperationalStateEvent.objects.filter(
            event_type='trip_changed',
            payload__trip_id=trip.id,
        ).latest('id')
        self.assertEqual(
            set(event.payload['excavator_ids']),
            {self.excavator.id, self.other_excavator.id},
        )

        source_after_send = self.client.get(reverse('excavator_work'))
        self.assertFalse(any(
            card['assignment'].truck_id == self.truck.id
            for card in source_after_send.context['truck_cards']
        ))
        self.assertTrue(any(
            item['truck_id'] == self.truck.id
            for item in source_after_send.context['assignment_snapshot_cards']
        ))
        dump_card = next(
            card for card in source_after_send.context['dump_cards']
            if card['point'].id == self.dump_point.id
        )
        dump_truck = next(item for item in dump_card['pending_trucks'] if item['trip_id'] == trip.id)
        self.assertEqual(dump_truck['transition_id'], handoff.id)
        self.assertEqual(dump_truck['transition_hide_at'], current.effective_at)

        new_client, _, _ = self.create_other_excavator_client()
        new_screen = new_client.get(reverse('excavator_work'))
        incoming = next(card for card in new_screen.context['truck_cards'] if card['assignment'].truck_id == self.truck.id)
        self.assertEqual(incoming['transfer']['direction'], 'incoming')
        self.assertEqual(incoming['transfer']['source_label'], '12')
        self.assertContains(new_screen, 'is-transfer-incoming')

        stale_target = new_client.post(
            reverse('excavator_truck_loaded'),
            data=json.dumps({
                'client_action_id': 'target-after-source-trip',
                'assignment_id': current.id,
                'truck_id': self.truck.id,
                'excavator_id': self.other_excavator.id,
                'dump_point_id': self.dump_point.id,
                'rock_type': self.rock.id,
                'loading_horizon': '125',
                'loading_block': '4',
            }),
            content_type='application/json',
        )
        self.assertEqual(stale_target.status_code, 409)
        self.assertEqual(
            Trip.objects.filter(truck=self.truck, status=TripStatus.LOADED_WAITING_UNLOAD).count(),
            1,
        )
        handoff.refresh_from_db()
        self.assertEqual(handoff.status, HaulAssignmentHandoffStatus.OPEN)

    def test_source_cannot_finish_transfer_at_or_after_deadline_without_reconcile(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        pending.effective_at = timezone.now() - timedelta(seconds=1)
        pending.save(update_fields=['effective_at'])

        loaded = self.post_truck_loaded(
            client_action_id='old-after-transfer-deadline',
            assignment=previous,
        )

        self.assertEqual(loaded.status_code, 409)
        self.assertFalse(Trip.objects.filter(truck=self.truck).exists())

    def test_newer_reassignment_replaces_old_dump_transition_identity(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        first_target, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        loaded = self.post_truck_loaded(
            client_action_id='source-trip-before-reassignment',
            assignment=previous,
        )
        self.assertEqual(loaded.status_code, 200, loaded.content)
        first_target.refresh_from_db()

        third_excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='14',
        )
        second_target, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=third_excavator,
            assigned_by=self.operator,
            now=timezone.now() + timedelta(seconds=1),
        )

        source_screen = self.client.get(reverse('excavator_work'))
        second_handoff = HaulAssignmentHandoff.objects.get(target_assignment=second_target)
        self.assertFalse(any(
            card['assignment'].truck_id == self.truck.id
            for card in source_screen.context['truck_cards']
        ))
        dump_card = next(
            card for card in source_screen.context['dump_cards']
            if card['point'].id == self.dump_point.id
        )
        dump_truck = next(item for item in dump_card['pending_trucks'] if item['truck_id'] == self.truck.id)
        self.assertEqual(dump_truck['transition_id'], second_handoff.id)
        self.assertEqual(dump_truck['transition_hide_at'], second_target.effective_at)

    def test_new_excavator_first_trip_atomically_consumes_old_handoff(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        current, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        handoff = HaulAssignmentHandoff.objects.get(
            source_assignment=previous,
            target_assignment=current,
        )
        new_client, new_operator, _ = self.create_other_excavator_client()

        new_loaded = new_client.post(
            reverse('excavator_truck_loaded'),
            data=json.dumps({
                'client_action_id': 'new-completes-first',
                'assignment_id': current.id,
                'truck_id': self.truck.id,
                'excavator_id': self.other_excavator.id,
                'dump_point_id': self.dump_point.id,
                'rock_type': self.rock.id,
                'loading_horizon': '125',
                'loading_block': '4',
            }),
            content_type='application/json',
        )
        self.assertEqual(new_loaded.status_code, 200)
        trip = Trip.objects.get(pk=new_loaded.json()['trip_id'])
        self.assertEqual(trip.excavator, self.other_excavator)
        self.assertEqual(trip.excavator_operator, new_operator)
        handoff.refresh_from_db()
        self.assertEqual(handoff.status, HaulAssignmentHandoffStatus.RESOLVED)
        self.assertEqual(handoff.resolved_by_trip, trip)

        old_retry = self.post_truck_loaded(client_action_id='old-loses-first-write')
        self.assertEqual(old_retry.status_code, 409)
        self.assertIn('право завершить погрузку использовано', old_retry.json()['error'])
        self.assertEqual(
            Trip.objects.filter(truck=self.truck, status=TripStatus.LOADED_WAITING_UNLOAD).count(),
            1,
        )

    def test_new_excavator_first_trip_accepts_timed_assignment_from_free(self):
        free_truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.truck_model,
            garage_number='80',
        )
        self.create_registered_driver_shift(
            free_truck,
            full_name='Водитель 80',
            access_code='200080',
        )
        pending, created = schedule_haul_assignment(
            truck=free_truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        self.assertTrue(created)
        new_client, new_operator, _ = self.create_other_excavator_client()

        loaded = new_client.post(
            reverse('excavator_truck_loaded'),
            data=json.dumps({
                'client_action_id': 'from-free-first-trip',
                'assignment_id': pending.id,
                'truck_id': free_truck.id,
                'excavator_id': self.other_excavator.id,
                'dump_point_id': self.dump_point.id,
                'rock_type': self.rock.id,
                'loading_horizon': '125',
                'loading_block': '4',
            }),
            content_type='application/json',
        )

        self.assertEqual(loaded.status_code, 200, loaded.content)
        pending.refresh_from_db()
        trip = Trip.objects.get(pk=loaded.json()['trip_id'])
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        self.assertEqual(trip.excavator, self.other_excavator)
        self.assertEqual(trip.excavator_operator, new_operator)
        self.assertFalse(HaulAssignmentHandoff.objects.filter(truck=free_truck).exists())

    def test_failed_target_trip_rolls_back_transfer_completion(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        handoff = HaulAssignmentHandoff.objects.get(
            source_assignment=previous,
            target_assignment=pending,
        )
        new_client, _, _ = self.create_other_excavator_client()
        new_client.raise_request_exception = False

        with patch('assignments.services._emit_assignment_changed', side_effect=RuntimeError('forced rollback')):
            response = new_client.post(
                reverse('excavator_truck_loaded'),
                data=json.dumps({
                    'client_action_id': 'target-forced-rollback',
                    'assignment_id': pending.id,
                    'truck_id': self.truck.id,
                    'excavator_id': self.other_excavator.id,
                    'dump_point_id': self.dump_point.id,
                    'rock_type': self.rock.id,
                    'loading_horizon': '125',
                    'loading_block': '4',
                }),
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 500)
        previous.refresh_from_db()
        pending.refresh_from_db()
        handoff.refresh_from_db()
        self.assertEqual(previous.status, AssignmentStatus.ACCEPTED)
        self.assertIsNone(previous.ended_at)
        self.assertEqual(pending.status, AssignmentStatus.PENDING)
        self.assertIsNone(pending.ended_at)
        self.assertEqual(handoff.status, HaulAssignmentHandoffStatus.OPEN)
        self.assertFalse(Trip.objects.filter(truck=self.truck).exists())

    def test_transfer_deadline_is_stable_across_both_screens_and_reload(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        handoff = HaulAssignmentHandoff.objects.get(
            source_assignment=previous,
            target_assignment=pending,
        )
        new_client, _, _ = self.create_other_excavator_client()

        old_first = self.client.get(reverse('excavator_work'))
        old_reload = self.client.get(reverse('excavator_work'))
        new_screen = new_client.get(reverse('excavator_work'))
        old_card = next(card for card in old_first.context['truck_cards'] if card['assignment'].truck_id == self.truck.id)
        old_reload_card = next(card for card in old_reload.context['truck_cards'] if card['assignment'].truck_id == self.truck.id)
        new_card = next(card for card in new_screen.context['truck_cards'] if card['assignment'].truck_id == self.truck.id)
        self.assertEqual(old_card['transfer']['deadline'], pending.effective_at)
        self.assertEqual(old_reload_card['transfer']['deadline'], pending.effective_at)
        self.assertEqual(new_card['transfer']['deadline'], pending.effective_at)
        self.assertEqual(handoff.target_assignment.effective_at, pending.effective_at)

    def test_active_old_trip_needs_no_handoff_when_reassignment_applies(self):
        trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        previous = HaulAssignment.objects.get(truck=self.truck)
        pending, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )

        apply_pending_haul_assignment(pending.id)

        previous.refresh_from_db()
        pending.refresh_from_db()
        trip.refresh_from_db()
        self.assertEqual(previous.status, AssignmentStatus.CANCELLED)
        self.assertEqual(pending.status, AssignmentStatus.ACCEPTED)
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.excavator, self.excavator)
        self.assertFalse(HaulAssignmentHandoff.objects.filter(
            truck=self.truck,
            status=HaulAssignmentHandoffStatus.OPEN,
        ).exists())

    def test_source_can_finish_loading_before_release_deadline(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, created = schedule_haul_release(
            truck=self.truck,
            assigned_by=self.operator,
        )
        self.assertTrue(created)
        pending_response = self.client.get(reverse('excavator_work'))
        pending_card = next(
            card for card in pending_response.context['truck_cards']
            if card['assignment'].truck_id == self.truck.id
        )
        self.assertEqual(pending_card['transfer']['kind'], 'release')
        self.assertEqual(pending_card['transfer']['route_label'], 'В свободные')
        self.assertEqual(pending_card['transfer']['deadline'], pending.effective_at)
        self.assertTrue(pending_card['can_drag'])
        self.assertTrue(pending_card['can_load'])
        self.assertNotEqual(pending_card['load_block_reason_code'], 'transfer_outgoing')

        loaded = self.post_truck_loaded(
            client_action_id='old-finishes-before-release',
            assignment=previous,
        )
        self.assertEqual(loaded.status_code, 200, loaded.content)
        trip = Trip.objects.get(pk=loaded.json()['trip_id'])
        pending.refresh_from_db()
        self.assertEqual(pending.status, AssignmentStatus.PENDING)
        source_after_send = self.client.get(reverse('excavator_work'))
        self.assertFalse(any(
            card['assignment'].truck_id == self.truck.id
            for card in source_after_send.context['truck_cards']
        ))
        dump_card = next(
            card for card in source_after_send.context['dump_cards']
            if card['point'].id == self.dump_point.id
        )
        dump_truck = next(item for item in dump_card['pending_trucks'] if item['trip_id'] == trip.id)
        self.assertEqual(dump_truck['transition_id'], f'assignment-{pending.id}')
        self.assertEqual(dump_truck['transition_hide_at'], pending.effective_at)

        cancelled = self.client.post(
            reverse('excavator_truck_loaded_cancel'),
            data=json.dumps({
                'client_action_id': 'pull-release-trip-back',
                'trip_id': trip.id,
                'truck_id': self.truck.id,
                'dump_point_id': self.dump_point.id,
            }),
            content_type='application/json',
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.content)
        source_after_cancel = self.client.get(reverse('excavator_work'))
        self.assertTrue(any(
            card['assignment'].truck_id == self.truck.id
            for card in source_after_cancel.context['truck_cards']
        ))

        apply_pending_haul_assignment(pending.id)

        self.assertNotIn(self.truck.id, projected_haul_assignments())
        self.assertFalse(HaulAssignmentHandoff.objects.filter(
            source_assignment=previous,
            target_assignment=pending,
        ).exists())
        loaded = self.post_truck_loaded(client_action_id='old-completes-after-release')
        self.assertEqual(loaded.status_code, 409)

    def test_outgoing_trip_badge_disappears_after_release_deadline_without_closing_trip(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, _ = schedule_haul_release(
            truck=self.truck,
            assigned_by=self.operator,
        )
        loaded = self.post_truck_loaded(
            client_action_id='release-trip-survives-visual-expiry',
            assignment=previous,
        )
        self.assertEqual(loaded.status_code, 200, loaded.content)
        trip = Trip.objects.get(pk=loaded.json()['trip_id'])

        apply_pending_haul_assignment(pending.id)
        after_deadline = self.client.get(reverse('excavator_work'))

        self.assertFalse(any(
            card['assignment'].truck_id == self.truck.id
            for card in after_deadline.context['truck_cards']
        ))
        self.assertFalse(any(
            item['trip_id'] == trip.id
            for card in after_deadline.context['dump_cards']
            for item in card['pending_trucks']
        ))
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertIsNone(trip.completed_at)
        self.assertIsNone(trip.unload_received_at)

    def test_trip_created_before_release_is_not_hidden_by_later_transition(self):
        loaded = self.post_truck_loaded(client_action_id='trip-before-release-transition')
        self.assertEqual(loaded.status_code, 200, loaded.content)
        trip = Trip.objects.get(pk=loaded.json()['trip_id'])
        pending, _ = schedule_haul_release(
            truck=self.truck,
            assigned_by=self.operator,
            now=trip.created_at + timedelta(seconds=1),
        )

        apply_pending_haul_assignment(pending.id)
        after_release = self.client.get(reverse('excavator_work'))

        dump_card = next(
            card for card in after_release.context['dump_cards']
            if card['point'].id == self.dump_point.id
        )
        dump_truck = next(
            item for item in dump_card['pending_trucks']
            if item['trip_id'] == trip.id
        )
        self.assertEqual(dump_truck['transition_id'], '')
        self.assertIsNone(dump_truck['transition_hide_at'])

    def test_source_cannot_finish_release_at_or_after_deadline_without_reconcile(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        pending, _ = schedule_haul_release(
            truck=self.truck,
            assigned_by=self.operator,
        )
        pending.effective_at = timezone.now() - timedelta(seconds=1)
        pending.save(update_fields=['effective_at'])

        loaded = self.post_truck_loaded(
            client_action_id='old-after-release-deadline',
            assignment=previous,
        )

        self.assertEqual(loaded.status_code, 409)
        self.assertFalse(Trip.objects.filter(truck=self.truck).exists())

    def test_orphaned_release_handoff_is_expired_and_never_returns_old_card(self):
        source = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        now = timezone.now()
        source.status = AssignmentStatus.CANCELLED
        source.ended_at = now
        source.save(update_fields=['status', 'ended_at'])
        released = HaulAssignment.objects.create(
            truck=self.truck,
            excavator=self.excavator,
            assigned_by=self.operator,
            action=HaulAssignmentAction.RELEASE,
            status=AssignmentStatus.CANCELLED,
            effective_at=now - timedelta(seconds=1),
            ended_at=now,
        )
        shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        orphaned = HaulAssignmentHandoff.objects.create(
            truck=self.truck,
            source_assignment=source,
            target_assignment=released,
            source_excavator=self.excavator,
            source_shift=shift,
            status=HaulAssignmentHandoffStatus.OPEN,
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(any(
            card['assignment'].truck_id == self.truck.id
            for card in response.context['truck_cards']
        ))
        self.assertNotContains(response, 'data-assignment-id="%s"' % released.id)
        orphaned.refresh_from_db()
        self.assertEqual(orphaned.status, HaulAssignmentHandoffStatus.EXPIRED)
        self.assertIsNotNone(orphaned.resolved_at)

    def test_stale_cancelled_transfer_target_cannot_mask_current_assignment(self):
        source = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        target, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        handoff = HaulAssignmentHandoff.objects.get(target_assignment=target)
        apply_pending_haul_assignment(target.id)

        old_response = self.client.get(reverse('excavator_work'))
        new_client, _, _ = self.create_other_excavator_client()
        new_response = new_client.get(reverse('excavator_work'))

        source.refresh_from_db()
        target.refresh_from_db()
        handoff.refresh_from_db()
        self.assertEqual(source.status, AssignmentStatus.CANCELLED)
        self.assertEqual(target.status, AssignmentStatus.ACCEPTED)
        self.assertEqual(handoff.status, HaulAssignmentHandoffStatus.EXPIRED)
        self.assertFalse(any(
            card['assignment'].truck_id == self.truck.id
            for card in old_response.context['truck_cards']
        ))
        current = next(
            card for card in new_response.context['truck_cards']
            if card['assignment'].truck_id == self.truck.id
        )
        self.assertIsNone(current['transfer'])

    def test_rapid_reassignments_leave_no_more_than_one_successful_loading(self):
        first_previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        first_target, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        other_client, _, _ = self.create_other_excavator_client()
        second_target, created = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.excavator,
            assigned_by=self.operator,
            expected_state_id=first_target.id,
        )
        self.assertFalse(created)
        self.assertEqual(second_target.id, first_previous.id)

        self.assertEqual(
            HaulAssignmentHandoff.objects.filter(
                truck=self.truck,
                status=HaulAssignmentHandoffStatus.OPEN,
            ).count(),
            0,
        )
        projected = projected_haul_assignments()
        self.assertEqual(projected[self.truck.id].id, first_previous.id)
        self.assertEqual(projected[self.truck.id].excavator_id, self.excavator.id)
        source_shift = EmployeeShift.objects.get(
            employee=self.operator,
            closed_at__isnull=True,
        )
        visible_load_assignments = excavator_load_assignment_queryset(source_shift)
        self.assertEqual(
            list(visible_load_assignments.values_list('id', flat=True)),
            [first_previous.id],
        )

        current_loaded = self.post_truck_loaded(client_action_id='rapid-current-first')
        self.assertEqual(current_loaded.status_code, 200)
        trip = Trip.objects.get(pk=current_loaded.json()['trip_id'])
        self.assertEqual(trip.excavator, self.excavator)
        self.assertFalse(
            HaulAssignmentHandoff.objects.filter(
                truck=self.truck,
                status=HaulAssignmentHandoffStatus.OPEN,
            ).exists()
        )
        stale_loaded = other_client.post(
            reverse('excavator_truck_loaded'),
            data=json.dumps({
                'client_action_id': 'rapid-old-loses',
                'truck_id': self.truck.id,
                'excavator_id': self.other_excavator.id,
                'dump_point_id': self.dump_point.id,
                'rock_type': self.rock.id,
                'loading_horizon': '125',
                'loading_block': '4',
            }),
            content_type='application/json',
        )
        self.assertEqual(stale_loaded.status_code, 409)
        self.assertEqual(
            Trip.objects.filter(
                truck=self.truck,
                status__in=(TripStatus.ACTIVE, TripStatus.LOADED_WAITING_UNLOAD),
            ).count(),
            1,
        )

    def test_reassignment_to_third_excavator_expires_old_target_and_notifies_all(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        first_target, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        third_excavator = Equipment.objects.create(
            equipment_type=self.excavator_type,
            model=self.excavator_model,
            garage_number='14',
        )
        second_target, created = schedule_haul_assignment(
            truck=self.truck,
            excavator=third_excavator,
            assigned_by=self.operator,
            expected_state_id=first_target.id,
        )

        self.assertTrue(created)
        first_target.refresh_from_db()
        self.assertEqual(first_target.status, AssignmentStatus.CANCELLED)
        self.assertTrue(HaulAssignmentHandoff.objects.filter(
            source_assignment=previous,
            target_assignment=first_target,
            status=HaulAssignmentHandoffStatus.EXPIRED,
        ).exists())
        self.assertTrue(HaulAssignmentHandoff.objects.filter(
            source_assignment=previous,
            target_assignment=second_target,
            status=HaulAssignmentHandoffStatus.OPEN,
        ).exists())
        event = OperationalStateEvent.objects.filter(
            reason='HaulAssignment:assignment_pending',
            object_id=str(second_target.id),
        ).latest('version')
        self.assertEqual(
            set(event.payload['excavator_ids']),
            {self.excavator.id, self.other_excavator.id, third_excavator.id},
        )
        self.assertEqual(event.payload['source_excavator_id'], self.excavator.id)
        self.assertEqual(event.payload['target_excavator_id'], third_excavator.id)
        self.assertEqual(event.payload['effective_at'], second_target.effective_at.isoformat())

    def test_closing_source_shift_does_not_cancel_server_transfer(self):
        previous = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        current, _ = schedule_haul_assignment(
            truck=self.truck,
            excavator=self.other_excavator,
            assigned_by=self.operator,
        )
        source_shift = EmployeeShift.objects.get(employee=self.operator, closed_at__isnull=True)
        handoff = HaulAssignmentHandoff.objects.get(
            source_assignment=previous,
            target_assignment=current,
        )

        closed = self.client.post(
            reverse('excavator_shift_action'),
            data=json.dumps({
                'action': 'close',
                'shift_id': source_shift.pk,
                'client_action_id': 'close-source-with-handoff',
                'fuel': '88',
                'engine_hours': '1201',
            }),
            content_type='application/json',
        )
        self.assertEqual(closed.status_code, 200)
        handoff.refresh_from_db()
        self.assertEqual(handoff.status, HaulAssignmentHandoffStatus.OPEN)
        self.assertIsNone(handoff.resolved_at)
        self.assertIsNone(handoff.resolved_by_trip)

    def test_database_rejects_two_open_trips_for_one_truck(self):
        Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Trip.objects.create(
                    excavator=self.other_excavator,
                    truck=self.truck,
                    rock_type=self.rock,
                    dump_point=self.dump_point,
                    assigned_dump_point=self.dump_point,
                    status=TripStatus.ACTIVE,
                )

    def test_truck_loaded_creates_loaded_waiting_unload_trip(self):
        response = self.post_truck_loaded()

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode('utf-8'))
        trip = Trip.objects.get(id=payload['trip_id'])
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.truck, self.truck)
        self.assertEqual(trip.excavator, self.excavator)
        self.assertEqual(trip.dump_point, self.dump_point)
        self.assertEqual(trip.loading_horizon, '125')
        self.assertEqual(trip.loading_block, '4')
        self.assertEqual(str(trip.volume_m3), '49.40')
        self.assertEqual(str(trip.tonnage), '127.45')
        self.assertTrue(
            TripClientAction.objects.filter(
                action_type='truck_loaded',
                client_action_id='load-1',
                trip=trip,
                actor=self.operator,
            ).exists()
        )

    def test_truck_loaded_rejects_undefined_capacity_without_creating_trip(self):
        self.capacity_rule.delete()

        response = self.post_truck_loaded(client_action_id='missing-capacity')

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['error'],
            'Для выбранных модели самосвала и породы не настроена кубатура.',
        )
        self.assertFalse(Trip.objects.exists())
        self.assertFalse(
            TripClientAction.objects.filter(client_action_id='missing-capacity').exists()
        )

    def test_truck_loaded_rejects_undefined_density_without_creating_trip(self):
        self.rock.density = None
        self.rock.save(update_fields=['density'])

        response = self.post_truck_loaded(client_action_id='missing-density')

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['error'],
            'Для выбранной породы не настроена плотность.',
        )
        self.assertFalse(Trip.objects.exists())
        self.assertFalse(
            TripClientAction.objects.filter(client_action_id='missing-density').exists()
        )

    def test_legacy_truck_loaded_rejects_undefined_capacity_without_creating_trip(self):
        self.capacity_rule.delete()
        assignment = HaulAssignment.objects.get(
            truck=self.truck,
            excavator=self.excavator,
        )

        response = self.client.post(
            reverse('excavator_work'),
            data={
                'client_action_id': 'legacy-missing-capacity',
                'assignment': assignment.id,
                'rock_type': self.rock.id,
                'dump_point': self.dump_point.id,
                'loading_horizon': '125',
                'loading_block': '4',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()['errors']['__all__'],
            ['Для выбранной породы не настроены плотность или кубатура '
             'назначенных самосвалов.'],
        )
        self.assertFalse(Trip.objects.exists())
        self.assertFalse(
            TripClientAction.objects.filter(
                client_action_id='legacy-missing-capacity',
            ).exists()
        )

    def test_truck_loaded_closes_transfer_when_another_truck_remains_available(self):
        excavator_shift = EmployeeShift.objects.get(
            employee=self.operator,
            equipment=self.excavator,
            closed_at__isnull=True,
        )
        excavator_shift.opened_at = timezone.now() - timedelta(minutes=10)
        excavator_shift.save(update_fields=['opened_at'])
        second_truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            garage_number='22',
        )
        second_driver, _, second_shift = self.create_registered_driver_shift(
            second_truck,
            full_name='Сидоров С.С.',
            access_code='200022',
        )
        self.create_driver_assignment(second_truck, driver=second_driver, shift=second_shift)
        HaulAssignment.objects.create(
            truck=second_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )
        transfer_reason = DowntimeReason.objects.get(name='Перегон экскаватора')
        transfer = DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=transfer_reason,
            comment='Автоматически по производственному событию',
            started_at=timezone.now() - timedelta(minutes=5),
        )

        response = self.post_truck_loaded(client_action_id='close-transfer')

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode('utf-8'))
        self.assertFalse(payload['downtime_status']['active'])
        self.assertGreaterEqual(payload['downtime_status']['shift_total_seconds'], (5 * 60) - 1)
        transfer.refresh_from_db()
        self.assertIsNotNone(transfer.ended_at)
        self.assertFalse(
            DowntimeEvent.objects.filter(
                equipment=self.excavator,
                reason__name='Ожидание самосвалов',
                ended_at__isnull=True,
            ).exists()
        )

    def test_truck_loaded_starts_waiting_when_last_available_truck_is_sent(self):
        response = self.post_truck_loaded(client_action_id='last-loadable-truck')

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode('utf-8'))
        self.assertTrue(payload['downtime_status']['active'])
        self.assertEqual(payload['downtime_status']['reason'], 'Ожидание самосвалов')
        self.assertEqual(payload['downtime_status']['status_key'], 'yellow')
        waiting = DowntimeEvent.objects.get(
            equipment=self.excavator,
            reason__name='Ожидание самосвалов',
            ended_at__isnull=True,
        )
        self.assertEqual(waiting.employee, self.operator)
        self.assertEqual(waiting.comment, 'Автоматически по производственному событию')

    def test_waiting_truck_counts_batch_active_shifts_and_downtimes(self):
        with CaptureQueriesContext(connection) as one_truck:
            self.assertEqual(excavator_assigned_truck_counts(self.excavator), (1, 1, False, True))

        trucks = []
        for index in range(4):
            truck = Equipment.objects.create(
                equipment_type=self.truck_type, model=self.truck_model, garage_number=str(81 + index),
            )
            self.create_registered_driver_shift(truck, access_code=str(200081 + index))
            HaulAssignment.objects.create(
                truck=truck, excavator=self.excavator, status=AssignmentStatus.ACCEPTED,
            )
            trucks.append(truck)
        repair = DowntimeReason.objects.create(name='Ремонт самосвала для проверки автоожидания')
        DowntimeEvent.objects.create(equipment=trucks[0], reason=repair, started_at=timezone.now())

        with self.assertNumQueries(len(one_truck)):
            self.assertEqual(excavator_assigned_truck_counts(self.excavator), (5, 4, False, True))

    def test_automatic_waiting_requires_open_driver_shifts_for_all_assigned_trucks(self):
        truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='88')
        _, _, driver_shift = self.create_registered_driver_shift(truck, access_code='200088')
        driver_shift.closed_at = timezone.now()
        driver_shift.save(update_fields=['closed_at'])
        HaulAssignment.objects.create(
            truck=truck, excavator=self.excavator, status=AssignmentStatus.ACCEPTED,
        )
        repair = DowntimeReason.objects.create(name='Ремонт второго назначенного самосвала')
        DowntimeEvent.objects.create(equipment=truck, reason=repair, started_at=timezone.now())
        active_waiting = DowntimeEvent.objects.filter(
            equipment=self.excavator, reason=self.reason, ended_at__isnull=True,
        )
        fragment = {'_operational_fragment': 'excavator'}

        response = self.post_truck_loaded(client_action_id='last-available-other-shift-closed')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.get(reverse('excavator_work'), fragment).status_code, 200)
        self.assertFalse(active_waiting.exists())

        driver_shift.closed_at = None
        driver_shift.save(update_fields=['closed_at'])
        self.assertEqual(self.client.get(reverse('excavator_work'), fragment).status_code, 200)
        waiting = active_waiting.get()

        driver_shift.closed_at = timezone.now()
        driver_shift.save(update_fields=['closed_at'])
        self.assertEqual(self.client.get(reverse('excavator_work'), fragment).status_code, 200)
        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.ended_at)

    def test_waiting_does_not_start_with_inactive_assigned_truck(self):
        self.truck.is_active = False
        self.truck.save(update_fields=['is_active'])

        result = reconcile_excavator_waiting_for_trucks(
            self.excavator,
            self.operator,
            start_when_empty=True,
        )

        self.assertIsNone(result)
        self.assertFalse(
            DowntimeEvent.objects.filter(
                equipment=self.excavator,
                reason__name='Ожидание самосвалов',
                ended_at__isnull=True,
            ).exists()
        )

    def test_waiting_closes_when_inactive_truck_is_assigned(self):
        waiting = DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=timezone.now(),
            comment='Автоматически по производственному событию',
        )
        inactive_truck = Equipment.objects.create(
            equipment_type=self.truck_type,
            garage_number='88',
            is_active=False,
        )
        HaulAssignment.objects.create(
            truck=inactive_truck,
            excavator=self.excavator,
            status=AssignmentStatus.ACCEPTED,
        )

        result = reconcile_excavator_waiting_for_trucks(
            self.excavator,
            self.operator,
            start_when_empty=True,
        )

        self.assertIsNone(result)
        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.ended_at)

    def test_excavator_work_restores_waiting_when_no_truck_is_loadable(self):
        self.post_truck_loaded(client_action_id='waiting-before-refresh')
        DowntimeEvent.objects.filter(
            equipment=self.excavator,
            reason__name='Ожидание самосвалов',
            ended_at__isnull=True,
        ).delete()

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.status_code, 200)
        waiting = DowntimeEvent.objects.get(
            equipment=self.excavator,
            reason__name='Ожидание самосвалов',
            ended_at__isnull=True,
        )
        self.assertEqual(waiting.employee, self.operator)
        self.assertEqual(waiting.comment, 'Автоматически по производственному событию')

    def test_trip_unloaded_closes_excavator_waiting_when_truck_is_immediately_loadable(self):
        load_response = self.post_truck_loaded(client_action_id='waiting-unload')
        trip = Trip.objects.get(id=json.loads(load_response.content.decode('utf-8'))['trip_id'])
        waiting = DowntimeEvent.objects.get(
            equipment=self.excavator,
            reason__name='Ожидание самосвалов',
            ended_at__isnull=True,
        )

        finalize_trip_unloaded(trip, driver=self.driver, unloading_shift=self.truck_shift)

        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.ended_at)
        self.assertGreaterEqual(waiting.ended_at, trip.completed_at)
        self.assertLess(waiting.ended_at - trip.completed_at, timedelta(seconds=1))

    def test_truck_loaded_reuses_same_client_action_id(self):
        first_response = self.post_truck_loaded(client_action_id='same-action')
        second_response = self.post_truck_loaded(client_action_id='same-action')

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        first_payload = json.loads(first_response.content.decode('utf-8'))
        second_payload = json.loads(second_response.content.decode('utf-8'))
        self.assertEqual(first_payload['trip_id'], second_payload['trip_id'])
        self.assertTrue(second_payload['deduplicated'])
        self.assertEqual(second_payload['status'], TripStatus.LOADED_WAITING_UNLOAD)
        self.assertFalse(second_payload['refresh_required'])
        self.assertEqual(Trip.objects.count(), 1)
        self.assertEqual(TripClientAction.objects.count(), 1)

    def test_truck_loaded_late_retry_reports_actual_terminal_trip_status(self):
        first_response = self.post_truck_loaded(client_action_id='late-terminal-action')
        self.assertEqual(first_response.status_code, 200)
        trip = Trip.objects.get(id=first_response.json()['trip_id'])

        for status, expected_label in (
            (TripStatus.COMPLETED, 'Выполнен'),
            (TripStatus.CANCELLED, 'Отменен'),
        ):
            with self.subTest(status=status):
                trip.status = status
                trip.save(update_fields=['status'])

                retry_response = self.post_truck_loaded(
                    client_action_id='late-terminal-action',
                )

                self.assertEqual(retry_response.status_code, 200)
                payload = retry_response.json()
                self.assertTrue(payload['deduplicated'])
                self.assertEqual(payload['trip_id'], trip.id)
                self.assertEqual(payload['status'], status)
                self.assertEqual(payload['status_label'], expected_label)
                self.assertTrue(payload['refresh_required'])

    def test_truck_loaded_rejects_truck_already_waiting_unload(self):
        self.post_truck_loaded(client_action_id='first-load')

        response = self.post_truck_loaded(client_action_id='second-load')

        self.assertEqual(response.status_code, 409)
        self.assertEqual(Trip.objects.count(), 1)

    @override_settings(EXCAVATOR_MANUAL_LOADING_ENABLED=False)
    def test_truck_loaded_records_fact_without_assigned_driver(self):
        from trips.manual_loading import MANUAL_DUMP_CARD_VISIBILITY, reconcile_expired_manual_trips

        self.truck_shift.closed_at = timezone.now()
        self.truck_shift.save(update_fields=['closed_at'])

        response = self.post_truck_loaded(client_action_id='no-driver-shift')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])
        trip = Trip.objects.get()
        self.assertTrue(trip.driver_participation_recorded)
        self.assertIsNone(trip.driver_control_shift_id)
        self.assertIsNone(trip.actual_dump_point_id)
        self.assertEqual(
            reconcile_expired_manual_trips(now=trip.created_at + MANUAL_DUMP_CARD_VISIBILITY),
            [trip.pk],
        )
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.UNCONTROLLED)
        self.assertIsNone(trip.completed_at)

    def test_truck_loaded_records_fact_when_assigned_driver_has_no_open_shift(self):
        self.create_driver_assignment(self.truck, driver=self.driver, shift=self.truck_shift)
        self.truck_shift.closed_at = timezone.now()
        self.truck_shift.save(update_fields=['closed_at'])

        response = self.post_truck_loaded(client_action_id='driver-shift-not-started')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])
        trip = Trip.objects.get()
        self.assertEqual(trip.truck_id, self.truck.id)
        self.assertTrue(trip.driver_participation_recorded)
        self.assertIsNone(trip.driver_control_shift_id)

    def test_truck_loaded_rejects_assigned_truck_with_active_downtime(self):
        DowntimeEvent.objects.create(
            equipment=self.truck,
            employee=self.driver,
            reason=self.reason,
            started_at=timezone.now() - timedelta(minutes=5),
        )

        response = self.post_truck_loaded(client_action_id='truck-downtime')

        self.assertEqual(response.status_code, 409)
        payload = json.loads(response.content.decode('utf-8'))
        self.assertFalse(payload['ok'])
        self.assertIn('простое', payload['error'])
        self.assertEqual(Trip.objects.count(), 0)

    def test_waiting_for_loading_truck_stays_available_and_closes_on_load(self):
        waiting_reason, _ = DowntimeReason.objects.get_or_create(
            name='Ожидание погрузки',
            defaults={
                'short_label': 'Ожидание погрузки',
                'show_for_truck_driver': True,
            },
        )
        waiting = DowntimeEvent.objects.create(
            equipment=self.truck,
            employee=self.driver,
            reason=waiting_reason,
            started_at=timezone.now() - timedelta(minutes=5),
        )

        work_response = self.client.get(reverse('excavator_work'))

        card = work_response.context['truck_cards'][0]
        self.assertEqual(card['status_label'], 'Ожидание погрузки')
        self.assertTrue(card['is_waiting_for_loading'])
        self.assertTrue(card['can_load'])
        self.assertTrue(card['can_drag'])

        load_response = self.post_truck_loaded(client_action_id='waiting-loading-finished')

        self.assertEqual(load_response.status_code, 200)
        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.ended_at)

    def test_excavator_card_shows_actual_truck_downtime_reason(self):
        refuel_reason, _ = DowntimeReason.objects.get_or_create(
            name='Заправка',
            defaults={
                'short_label': 'Заправка',
                'show_for_truck_driver': True,
            },
        )
        DowntimeEvent.objects.create(
            equipment=self.truck,
            employee=self.driver,
            reason=refuel_reason,
            started_at=timezone.now() - timedelta(minutes=3),
        )

        response = self.client.get(reverse('excavator_work'))

        card = response.context['truck_cards'][0]
        self.assertEqual(card['status_label'], 'Заправка')
        self.assertFalse(card['can_load'])
        self.assertContains(response, '>Заправка</span>')

    def test_truck_loaded_publishes_operational_state_event(self):
        response = self.post_truck_loaded(client_action_id='event-load')

        self.assertEqual(response.status_code, 200)
        trip = Trip.objects.get()
        event = OperationalStateEvent.objects.filter(
            event_type='trip_changed',
            object_type='Trip',
            object_id=str(trip.id),
            reason='Trip:truck_loaded',
            payload__action='truck_loaded',
            payload__status=TripStatus.LOADED_WAITING_UNLOAD,
        ).first()
        self.assertIsNotNone(event)
        self.assertEqual(event.payload['trip_id'], trip.id)
        self.assertEqual(event.payload['assigned_dump_point_id'], self.dump_point.id)
        self.assertEqual(event.payload['dump_point_name'], self.dump_point.name)

    def test_dispatcher_assigned_truck_load_unload_cycle_allows_immediate_reuse(self):
        kkd = DumpPoint.objects.create(name='ККД')
        assignment = HaulAssignment.objects.get(truck=self.truck, excavator=self.excavator)
        start_response = self.client.get(reverse('excavator_work'))
        cards_by_number = {card['number']: card for card in start_response.context['truck_cards']}
        self.assertEqual(cards_by_number['21']['equipment_state_code'], 'assigned')
        self.assertTrue(cards_by_number['21']['can_drag'])

        load_response = self.post_truck_loaded(
            client_action_id='cycle-load',
            dump_point=kkd,
        )

        self.assertEqual(load_response.status_code, 200)
        load_payload = json.loads(load_response.content.decode('utf-8'))
        trip = Trip.objects.get(id=load_payload['trip_id'])
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.assigned_dump_point, kkd)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, AssignmentStatus.ACCEPTED)

        driver_client = self.client_class()
        driver_session = driver_client.session
        driver_session['employee_access_id'] = self.driver_access.id
        driver_session.save()
        driver_response = driver_client.get(reverse('driver_work'))

        self.assertEqual(driver_response.status_code, 200)
        self.assertEqual(driver_response.context['active_trip'], trip)
        self.assertEqual(driver_response.context['driver_status'], 'ЗАГРУЖЕН')
        self.assertEqual(str(driver_response.context['driver_dial_label']), 'ККД')

        complete_response = driver_client.post(
            reverse('driver_complete_trip', args=[trip.id]),
            data={'client_action_id': 'cycle-unload'},
        )

        self.assertEqual(complete_response.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.driver, self.driver)
        self.assertEqual(trip.unloading_shift, self.truck_shift)

        finish_response = self.client.get(reverse('excavator_work'))
        finish_cards_by_number = {card['number']: card for card in finish_response.context['truck_cards']}
        returned_card = finish_cards_by_number['21']
        self.assertEqual(returned_card['equipment_state_code'], 'assigned')
        self.assertEqual(returned_card['load_block_reason_code'], '')
        self.assertEqual(returned_card['status_label'], 'Назначена')
        self.assertTrue(returned_card['can_drag'])
        self.assertTrue(returned_card['can_load'])

        immediate_reload = self.post_truck_loaded(client_action_id='cycle-immediate-reload')
        self.assertEqual(immediate_reload.status_code, 200, immediate_reload.content)
        next_trip = Trip.objects.get(pk=immediate_reload.json()['trip_id'])
        self.assertNotEqual(next_trip.pk, trip.pk)
        self.assertEqual(next_trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.COMPLETED)

        lost_response_retry = self.post_truck_loaded(client_action_id='cycle-immediate-reload')
        self.assertEqual(lost_response_retry.status_code, 200, lost_response_retry.content)
        self.assertEqual(lost_response_retry.json()['trip_id'], next_trip.pk)
        self.assertEqual(Trip.objects.count(), 2)

    @override_settings(TRUCK_POST_UNLOAD_COOLDOWN_SECONDS=600)
    def test_completed_trip_age_and_garage_number_never_restore_post_unload_cooldown(self):
        """Old environment value and the former TEST-1 exception cannot revive E2."""
        for garage_number in ('21', 'ТЕСТ-1'):
            self.truck.garage_number = garage_number
            self.truck.save(update_fields=['garage_number'])
            for elapsed_seconds in (0, 1, 599, 600):
                with self.subTest(garage_number=garage_number, elapsed_seconds=elapsed_seconds):
                    savepoint = transaction.savepoint()
                    try:
                        completed_at = timezone.now() - timedelta(seconds=elapsed_seconds)
                        previous_trip = Trip.objects.create(
                            excavator=self.excavator,
                            truck=self.truck,
                            excavator_operator=self.operator,
                            driver=self.driver,
                            unloading_shift=self.truck_shift,
                            rock_type=self.rock,
                            dump_point=self.dump_point,
                            assigned_dump_point=self.dump_point,
                            actual_dump_point=self.dump_point,
                            status=TripStatus.COMPLETED,
                            loaded_at=completed_at - timedelta(minutes=5),
                            completed_at=completed_at,
                        )

                        screen = self.client.get(reverse('excavator_work'))
                        card = next(
                            item for item in screen.context['truck_cards']
                            if item['assignment'].truck_id == self.truck.id
                        )
                        self.assertEqual(card['load_block_reason_code'], '')
                        self.assertEqual(card['equipment_state_code'], 'assigned')
                        self.assertTrue(card['can_drag'])
                        self.assertTrue(card['can_load'])

                        loaded = self.post_truck_loaded(
                            client_action_id=f'e2-{garage_number}-{elapsed_seconds}',
                        )
                        self.assertEqual(loaded.status_code, 200, loaded.content)
                        next_trip = Trip.objects.get(pk=loaded.json()['trip_id'])
                        self.assertNotEqual(next_trip.pk, previous_trip.pk)
                        previous_trip.refresh_from_db()
                        self.assertEqual(previous_trip.status, TripStatus.COMPLETED)
                        self.assertEqual(previous_trip.completed_at, completed_at)
                    finally:
                        transaction.savepoint_rollback(savepoint)

    @override_settings(
        EXCAVATOR_MANUAL_LOADING_ENABLED=True,
        TRUCK_POST_UNLOAD_COOLDOWN_SECONDS=600,
    )
    def test_passive_driver_manual_load_remains_available_immediately_after_unload(self):
        completed_at = timezone.now()
        previous_trip = Trip.objects.create(
            excavator=self.excavator,
            truck=self.truck,
            excavator_operator=self.operator,
            driver=self.driver,
            unloading_shift=self.truck_shift,
            rock_type=self.rock,
            dump_point=self.dump_point,
            assigned_dump_point=self.dump_point,
            actual_dump_point=self.dump_point,
            status=TripStatus.COMPLETED,
            loaded_at=completed_at - timedelta(minutes=5),
            completed_at=completed_at,
        )

        screen = self.client.get(reverse('excavator_work'))
        card = next(
            item for item in screen.context['truck_cards']
            if item['assignment'].truck_id == self.truck.id
        )
        self.assertEqual(card['load_block_reason_code'], 'driver_offline')
        self.assertTrue(card['manual_available'])
        self.assertNotIn('Возвращается к экскаватору', card['status_label'])

        loaded = self.post_truck_loaded(
            client_action_id='e2-passive-manual-immediate',
            manual_control=True,
        )
        self.assertEqual(loaded.status_code, 200, loaded.content)
        next_trip = Trip.objects.get(pk=loaded.json()['trip_id'])
        self.assertNotEqual(next_trip.pk, previous_trip.pk)
        self.assertTrue(next_trip.driver_participation_recorded)
        self.assertIsNone(next_trip.driver_control_shift_id)
        previous_trip.refresh_from_db()
        self.assertEqual(previous_trip.status, TripStatus.COMPLETED)

    def test_waiting_for_unloading_uses_hold_and_closes_with_trip(self):
        driver_client = self.client_class()
        session = driver_client.session
        session['employee_access_id'] = self.driver_access.id
        session.save()
        reason_names = (
            'Ожидание разгрузки',
            'Ожидание разгрузки ККД',
            'Ожидание разгрузки СКДР',
        )

        for index, reason_name in enumerate(reason_names, start=1):
            with self.subTest(reason=reason_name):
                load_response = self.post_truck_loaded(
                    client_action_id=f'waiting-unload-one-tap-{index}',
                )
                self.assertEqual(load_response.status_code, 200)
                trip = Trip.objects.get(id=load_response.json()['trip_id'])
                waiting_reason = DowntimeReason.objects.get(name=reason_name)
                waiting = DowntimeEvent.objects.create(
                    equipment=self.truck,
                    employee=self.driver,
                    reason=waiting_reason,
                    started_at=timezone.now() - timedelta(minutes=2),
                )

                work_response = driver_client.get(reverse('driver_work'))

                self.assertTrue(work_response.context['driver_unloading_wait_active'])
                self.assertEqual(
                    work_response.context['driver_dial_note'],
                    waiting_reason.button_label.upper(),
                )
                # Разгрузка и в ожидании разгрузки — удержанием со шкалой (26.09.2026).
                self.assertContains(work_response, 'data-driver-unload-one-tap="false"')
                self.assertContains(work_response, 'is-waiting-unload')

                complete_response = driver_client.post(
                    reverse('driver_complete_trip', args=[trip.id]),
                    data={'client_action_id': f'waiting-unload-complete-{index}'},
                )

                self.assertEqual(complete_response.status_code, 302)
                waiting.refresh_from_db()
                trip.refresh_from_db()
                self.assertIsNotNone(waiting.ended_at)
                self.assertEqual(waiting.ended_at, trip.completed_at)
                self.assertEqual(trip.status, TripStatus.COMPLETED)
                trip.completed_at = timezone.now() - timedelta(minutes=11)
                trip.save(update_fields=['completed_at'])

    def test_unloading_trip_keeps_unrelated_truck_downtime_open(self):
        load_response = self.post_truck_loaded(client_action_id='unrelated-downtime-load')
        trip = Trip.objects.get(id=load_response.json()['trip_id'])
        refuel_reason, _ = DowntimeReason.objects.get_or_create(
            name='Заправка',
            defaults={'show_for_truck_driver': True},
        )
        refuel = DowntimeEvent.objects.create(
            equipment=self.truck,
            employee=self.driver,
            reason=refuel_reason,
            started_at=timezone.now() - timedelta(minutes=2),
        )
        driver_client = self.client_class()
        session = driver_client.session
        session['employee_access_id'] = self.driver_access.id
        session.save()

        response = driver_client.post(
            reverse('driver_complete_trip', args=[trip.id]),
            data={'client_action_id': 'unrelated-downtime-complete'},
        )

        self.assertEqual(response.status_code, 302)
        refuel.refresh_from_db()
        self.assertIsNone(refuel.ended_at)

    def test_truck_loaded_cancel_returns_truck_to_assigned_state(self):
        no_access_response = Client().post(
            reverse('excavator_truck_loaded_cancel'),
            data=json.dumps({
                'client_action_id': 'cancel-without-access',
                'truck_id': self.truck.id,
                'trip_id': 1,
                'dump_point_id': self.dump_point.id,
            }),
            content_type='application/json',
        )
        self.assertEqual(no_access_response.status_code, 403)
        self.assertEqual(
            no_access_response.json()['error'],
            'Нет доступа к экрану Экскаваторщика.',
        )

        missing_action_response = self.client.post(
            reverse('excavator_truck_loaded_cancel'),
            data=json.dumps({
                'truck_id': self.truck.id,
                'trip_id': 1,
                'dump_point_id': self.dump_point.id,
            }),
            content_type='application/json',
        )
        self.assertEqual(missing_action_response.status_code, 400)
        self.assertEqual(
            missing_action_response.json()['error'],
            'Не передан client_action_id.',
        )

        invalid_parameters_response = self.client.post(
            reverse('excavator_truck_loaded_cancel'),
            data=json.dumps({
                'client_action_id': 'cancel-invalid-parameters',
                'truck_id': self.truck.id,
                'trip_id': 'not-an-integer',
                'dump_point_id': self.dump_point.id,
            }),
            content_type='application/json',
        )
        self.assertEqual(invalid_parameters_response.status_code, 400)
        self.assertEqual(
            invalid_parameters_response.json()['error'],
            'Некорректные параметры действия.',
        )

        missing_trip_response = self.client.post(
            reverse('excavator_truck_loaded_cancel'),
            data=json.dumps({
                'client_action_id': 'cancel-missing-trip',
                'truck_id': self.truck.id,
                'trip_id': 999999,
                'dump_point_id': self.dump_point.id,
            }),
            content_type='application/json',
        )
        self.assertEqual(missing_trip_response.status_code, 409)
        self.assertEqual(
            missing_trip_response.json()['error'],
            'Незакрытый рейс для отмены не найден.',
        )

        load_response = self.post_truck_loaded(client_action_id='cancel-load')
        trip = Trip.objects.get(id=json.loads(load_response.content.decode('utf-8'))['trip_id'])
        other_dump_point = DumpPoint.objects.create(name='Другая точка разгрузки')

        dump_mismatch_response = self.client.post(
            reverse('excavator_truck_loaded_cancel'),
            data=json.dumps({
                'client_action_id': 'cancel-dump-mismatch',
                'truck_id': trip.truck_id,
                'trip_id': trip.id,
                'dump_point_id': other_dump_point.id,
            }),
            content_type='application/json',
        )
        self.assertEqual(dump_mismatch_response.status_code, 409)
        self.assertEqual(
            dump_mismatch_response.json()['error'],
            'Точка разгрузки в действии не совпадает с рейсом.',
        )
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertFalse(
            TripClientAction.objects.filter(
                action_type='truck_loaded_cancel',
                client_action_id='cancel-dump-mismatch',
            ).exists()
        )

        response = self.post_truck_loaded_cancel(trip)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode('utf-8'))
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        self.assertIsNotNone(trip.cancelled_at)
        self.assertEqual(payload['equipment_state'], 'assigned')
        self.assertEqual(payload['status'], TripStatus.CANCELLED)
        self.assertTrue(
            TripClientAction.objects.filter(
                action_type='truck_loaded_cancel',
                client_action_id='cancel-1',
                trip=trip,
                actor=self.operator,
            ).exists()
        )
        self.assertFalse(
            DowntimeEvent.objects.filter(
                equipment=self.excavator,
                reason__name='Ожидание самосвалов',
                ended_at__isnull=True,
            ).exists()
        )

    def test_truck_loaded_cancel_reuses_same_client_action_id(self):
        load_response = self.post_truck_loaded(client_action_id='cancel-same-load')
        trip = Trip.objects.get(id=json.loads(load_response.content.decode('utf-8'))['trip_id'])

        first_response = self.post_truck_loaded_cancel(trip, client_action_id='same-cancel')
        second_response = self.post_truck_loaded_cancel(trip, client_action_id='same-cancel')

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        second_payload = json.loads(second_response.content.decode('utf-8'))
        self.assertTrue(second_payload['deduplicated'])
        self.assertEqual(TripClientAction.objects.filter(action_type='truck_loaded_cancel').count(), 1)

    def test_truck_loaded_cancel_publishes_operational_state_event(self):
        load_response = self.post_truck_loaded(client_action_id='cancel-event-load')
        trip = Trip.objects.get(id=json.loads(load_response.content.decode('utf-8'))['trip_id'])

        response = self.post_truck_loaded_cancel(trip, client_action_id='cancel-event')

        self.assertEqual(response.status_code, 200)
        event = OperationalStateEvent.objects.filter(
            event_type='trip_changed',
            object_type='Trip',
            object_id=str(trip.id),
            reason='Trip:truck_loaded_cancel',
            payload__action='truck_loaded_cancel',
            payload__status=TripStatus.CANCELLED,
        ).first()
        self.assertIsNotNone(event)

    def test_excavator_downtime_action_creates_and_closes_downtime_event(self):
        start_response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({
                'action': 'start',
                'reason_id': self.reason.id,
                'client_action_id': 'test-start',
            }),
            content_type='application/json',
        )

        self.assertEqual(start_response.status_code, 200)
        start_payload = json.loads(start_response.content.decode('utf-8'))
        event = DowntimeEvent.objects.get(equipment=self.excavator)
        self.assertEqual(event.reason, self.reason)
        self.assertEqual(event.employee, self.operator)
        self.assertIsNone(event.ended_at)
        self.assertEqual(start_payload['action'], 'downtime_started')
        self.assertTrue(start_payload['active'])
        self.assertEqual(start_payload['equipment_state_code'], 'waiting')
        self.assertEqual(start_payload['status_key'], 'yellow')
        self.assertIn('started_at', start_payload)
        self.assertIn('elapsed_seconds', start_payload)

        close_response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({'action': 'close', 'client_action_id': 'test-close'}),
            content_type='application/json',
        )
        event.refresh_from_db()

        self.assertEqual(close_response.status_code, 200)
        close_payload = json.loads(close_response.content.decode('utf-8'))
        self.assertIsNotNone(event.ended_at)
        self.assertEqual(close_payload['action'], 'downtime_closed')
        self.assertFalse(close_payload['active'])
        self.assertIn('elapsed_seconds', close_payload)
        self.assertIn('shift_total_seconds', close_payload)
        self.assertIn('shift_total_label', close_payload)

        ended_at = event.ended_at
        repeat_close_response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({'action': 'close', 'client_action_id': 'test-close-repeat'}),
            content_type='application/json',
        )
        event.refresh_from_db()

        self.assertEqual(repeat_close_response.status_code, 200)
        self.assertFalse(repeat_close_response.json()['active'])
        self.assertFalse(repeat_close_response.json()['closed'])
        self.assertEqual(event.ended_at, ended_at)
        self.assertEqual(DowntimeEvent.objects.filter(equipment=self.excavator).count(), 1)

    def test_excavator_downtime_is_locked_without_open_shift(self):
        EmployeeShift.objects.filter(
            employee=self.operator,
            closed_at__isnull=True,
        ).update(closed_at=timezone.now())

        page = self.client.get(reverse('excavator_work'))

        self.assertContains(page, 'data-eo-downtime-available="false"')
        self.assertContains(page, 'data-eo-screen="events" data-eo-downtime-available="false" aria-disabled="true"')
        self.assertNotContains(page, 'aria-label="Удерживайте 2 секунды, чтобы начать простой:')

        response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({
                'action': 'start',
                'reason_id': self.reason.id,
                'client_action_id': 'downtime-without-shift',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'Сначала нужно открыть смену на экскаваторе.')
        self.assertFalse(DowntimeEvent.objects.filter(equipment=self.excavator).exists())

    def test_excavator_downtime_action_rejects_reason_outside_role_reference(self):
        wrong_type = EquipmentType.objects.create(name='Погрузчик')
        wrong_reason = DowntimeReason.objects.create(
            name='Причина другого рабочего места',
            short_label='Другая',
            equipment_type=wrong_type,
            show_for_excavator_operator=True,
            sort_order=700,
        )

        response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({
                'action': 'start',
                'reason_id': wrong_reason.id,
                'client_action_id': 'wrong-reason',
            }),
            content_type='application/json',
        )

        payload = json.loads(response.content.decode('utf-8'))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(payload['ok'])
        self.assertIn('недоступна', payload['error'])
        self.assertFalse(DowntimeEvent.objects.filter(equipment=self.excavator, reason=wrong_reason).exists())

    def post_truck_loaded_cancel(self, trip, *, client_action_id='cancel-1'):
        return self.client.post(
            reverse('excavator_truck_loaded_cancel'),
            data=json.dumps({
                'client_action_id': client_action_id,
                'truck_id': trip.truck_id,
                'trip_id': trip.id,
                'dump_point_id': trip.assigned_dump_point_id or trip.actual_dump_point_id or trip.dump_point_id,
            }),
            content_type='application/json',
        )

    def test_excavator_downtime_action_publishes_state_payload_for_realtime(self):
        response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({
                'action': 'start',
                'reason_id': self.reason.id,
                'client_action_id': 'test-realtime-start',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        event = DowntimeEvent.objects.get(equipment=self.excavator)
        realtime_event = OperationalStateEvent.objects.filter(
            event_type='downtime_changed',
            object_type='DowntimeEvent',
            object_id=str(event.id),
            payload__action='downtime_started',
            payload__equipment_id=self.excavator.id,
            payload__equipment_state_code='waiting',
        ).first()
        self.assertIsNotNone(realtime_event)

    def test_excavator_events_screen_shows_elapsed_downtime_timer(self):
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=timezone.now() - timedelta(minutes=12),
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertContains(response, 'data-eo-active-duration')
        self.assertContains(response, 'data-eo-active-started-at=')
        self.assertContains(response, 'data-eo-downtime-state="waiting"')
        self.assertIn('startDowntimeTimer', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertContains(response, '>00:')
        self.assertNotContains(response, 'eo-downtime-clock')

    def test_excavator_events_screen_shows_current_shift_downtime_total_when_inactive(self):
        shift_start = timezone.now() - timedelta(hours=2)
        excavator_shift = EmployeeShift.objects.get(employee=self.operator, equipment=self.excavator, closed_at__isnull=True)
        excavator_shift.opened_at = shift_start
        excavator_shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(
            name='Сменный итог простоя',
            equipment_type=self.excavator.equipment_type,
            show_for_excavator_operator=True,
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=reason,
            started_at=shift_start + timedelta(minutes=10),
            ended_at=shift_start + timedelta(minutes=25),
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertEqual(response.context['shift_downtime_total_seconds'], 15 * 60)
        self.assertContains(response, 'data-eo-shift-downtime-seconds="900"')
        self.assertContains(response, '>00:15:00</b>')
        self.assertNotContains(response, '>активен<')

    def test_excavator_downtime_status_get_returns_current_shift_total_when_inactive(self):
        shift_start = timezone.now() - timedelta(hours=2)
        excavator_shift = EmployeeShift.objects.get(employee=self.operator, equipment=self.excavator, closed_at__isnull=True)
        excavator_shift.opened_at = shift_start
        excavator_shift.save(update_fields=['opened_at'])
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=shift_start + timedelta(minutes=10),
            ended_at=shift_start + timedelta(minutes=25),
        )

        response = self.client.get(reverse('excavator_downtime_action'))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload['active'])
        self.assertEqual(payload['shift_total_seconds'], 15 * 60)
        self.assertEqual(payload['shift_total_label'], '00:15:00')

    def test_excavator_events_screen_shows_totals_only_on_used_reason_buttons(self):
        now = timezone.now()
        shift_start = now - timedelta(hours=2)
        excavator_shift = EmployeeShift.objects.get(
            employee=self.operator,
            equipment=self.excavator,
            closed_at__isnull=True,
        )
        excavator_shift.opened_at = shift_start
        excavator_shift.save(update_fields=['opened_at'])
        second_reason = DowntimeReason.objects.create(
            name='Ремонт по смене',
            short_label='Ремонт',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
            sort_order=200,
        )
        unused_reason = DowntimeReason.objects.create(
            name='Не использовалась',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
            sort_order=300,
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=shift_start + timedelta(minutes=10),
            ended_at=shift_start + timedelta(minutes=20),
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=shift_start + timedelta(minutes=30),
            ended_at=shift_start + timedelta(minutes=35),
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=second_reason,
            started_at=shift_start + timedelta(minutes=40),
            ended_at=shift_start + timedelta(minutes=47),
        )

        response = self.client.get(reverse('excavator_work'))

        cards = {card['reason'].id: card for card in response.context['downtime_reason_cards']}
        self.assertEqual(cards[self.reason.id]['total_seconds'], 15 * 60)
        self.assertEqual(cards[self.reason.id]['total_label'], '00:15:00')
        self.assertTrue(cards[self.reason.id]['is_used'])
        self.assertEqual(cards[second_reason.id]['total_seconds'], 7 * 60)
        self.assertTrue(cards[second_reason.id]['is_used'])
        self.assertEqual(cards[unused_reason.id]['total_seconds'], 0)
        self.assertFalse(cards[unused_reason.id]['is_used'])
        self.assertEqual(response.context['shift_downtime_total_seconds'], 22 * 60)
        self.assertContains(response, 'data-eo-reason-seconds="900"')
        self.assertContains(response, 'mobile-downtime__reason status-yellow is-used')
        self.assertContains(response, '>00:15:00</span>')
        self.assertContains(response, 'data-eo-reason-duration hidden>00:00:00</span>')

    def test_excavator_active_downtime_header_keeps_total_for_whole_shift(self):
        now = timezone.now()
        shift_start = now - timedelta(hours=2)
        excavator_shift = EmployeeShift.objects.get(
            employee=self.operator,
            equipment=self.excavator,
            closed_at__isnull=True,
        )
        excavator_shift.opened_at = shift_start
        excavator_shift.save(update_fields=['opened_at'])
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=shift_start + timedelta(minutes=10),
            ended_at=shift_start + timedelta(minutes=20),
        )
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=now - timedelta(minutes=5),
        )

        response = self.client.get(reverse('excavator_work'))

        total_seconds = response.context['shift_downtime_total_seconds']
        self.assertGreaterEqual(total_seconds, (15 * 60) - 1)
        self.assertLessEqual(total_seconds, (15 * 60) + 1)
        total_label = response.context['shift_downtime_total_label']
        self.assertContains(response, f'<b data-eo-active-duration>{total_label}</b>', html=True)
        self.assertContains(response, 'data-eo-active-reason-id=')
        self.assertContains(response, 'data-eo-reason-duration')

    def test_excavator_switching_downtime_reason_preserves_category_intervals(self):
        excavator_shift = EmployeeShift.objects.get(
            employee=self.operator,
            equipment=self.excavator,
            closed_at__isnull=True,
        )
        excavator_shift.opened_at = timezone.now() - timedelta(hours=1)
        excavator_shift.save(update_fields=['opened_at'])
        active_event = DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=timezone.now() - timedelta(minutes=8),
        )
        second_reason = DowntimeReason.objects.create(
            name='Технический ремонт',
            short_label='Ремонт',
            equipment_type=self.excavator_type,
            show_for_excavator_operator=True,
            sort_order=200,
        )

        response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({
                'action': 'start',
                'reason_id': second_reason.id,
                'client_action_id': 'switch-reason',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        events = list(DowntimeEvent.objects.filter(equipment=self.excavator).order_by('started_at', 'id'))
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].id, active_event.id)
        self.assertIsNotNone(events[0].ended_at)
        self.assertEqual(events[0].reason, self.reason)
        self.assertEqual(events[1].reason, second_reason)
        self.assertIsNone(events[1].ended_at)
        self.assertEqual(events[0].ended_at, events[1].started_at)
        self.assertEqual(payload['action'], 'downtime_switched')
        self.assertEqual(payload['reason_id'], second_reason.id)
        self.assertGreaterEqual(payload['reason_totals'][str(self.reason.id)], (8 * 60) - 1)
        # The replacement interval starts at the payload timestamp, so its
        # accumulated whole-second total is legitimately zero on a fast run.
        self.assertEqual(payload['reason_totals'].get(str(second_reason.id), 0), 0)
        self.assertGreaterEqual(payload['shift_total_seconds'], (8 * 60) - 1)

    def test_excavator_reselecting_active_reason_does_not_split_interval(self):
        active_event = DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=timezone.now() - timedelta(minutes=3),
        )

        response = self.client.post(
            reverse('excavator_downtime_action'),
            data=json.dumps({
                'action': 'start',
                'reason_id': self.reason.id,
                'client_action_id': 'repeat-reason',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['action'], 'downtime_updated')
        self.assertEqual(DowntimeEvent.objects.filter(equipment=self.excavator).count(), 1)
        active_event.refresh_from_db()
        self.assertIsNone(active_event.ended_at)

    def test_excavator_shift_totals_preserve_transferred_downtime_attribution(self):
        now = timezone.now()
        excavator_shift = EmployeeShift.objects.get(
            employee=self.operator,
            equipment=self.excavator,
            closed_at__isnull=True,
        )
        excavator_shift.opened_at = now - timedelta(minutes=30)
        excavator_shift.save(update_fields=['opened_at'])
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=now - timedelta(minutes=45),
        )

        response = self.client.get(reverse('excavator_downtime_action'))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['shift_total_seconds'], 0)
        self.assertEqual(payload['reason_totals'], {})
        self.assertFalse(payload['active_counts_towards_shift'])

    def test_excavator_close_downtime_button_disabled_without_active_downtime(self):
        response = self.client.get(reverse('excavator_work'))

        self.assertContains(response, 'data-eo-close-event')
        self.assertContains(response, 'disabled aria-disabled="true"')
        self.assertContains(response, 'mobile-shift__action mobile-shift__action--danger')
        self.assertIn('is-disabled', excavator_screen_script('excavator-work-screen-v1.js'))
        self.assertContains(response, 'class="mobile-shift__actions mobile-downtime__actions"')
        self.assertContains(response, '<span data-mobile-shift-label>Завершить простой</span>', html=True)

    def test_excavator_close_downtime_button_enabled_with_active_downtime(self):
        DowntimeEvent.objects.create(
            equipment=self.excavator,
            employee=self.operator,
            reason=self.reason,
            started_at=timezone.now() - timedelta(minutes=7),
        )

        response = self.client.get(reverse('excavator_work'))

        self.assertContains(response, 'data-eo-close-event')
        self.assertNotContains(response, 'data-eo-close-event disabled aria-disabled="true"')
        self.assertNotContains(response, 'eo-primary-action is-disabled')
        self.assertContains(response, 'aria-label="Завершить активный простой"')
        self.assertContains(response, 'mobile-shift__action--instant')

    def test_excavator_downtime_controls_use_single_click_without_hold_or_modal(self):
        response = self.client.get(reverse('excavator_work'))
        html = response.content.decode('utf-8')

        source = excavator_screen_script('excavator-work-screen-v1.js', 'excavator-work-runtime-v1.js')
        self.assertIn('button.addEventListener("click", function (event)', source)
        self.assertIn('closeEvent.addEventListener("click", function (event)', source)
        self.assertIn('var downtimeActionPending = false;', source)
        self.assertIn('if (downtimeActionPending || button.disabled', source)
        self.assertIn('downtimeStatusSyncGeneration += 1;', source)
        self.assertIn('|| downtimeActionPending', source)
        self.assertIn(
            'if (downtimeActionPending || hasFreshExcavatorFieldEvents()) return Promise.resolve(null);',
            source,
        )
        self.assertIn('if (!eventsScreen || eventsScreen.dataset.eoDowntimeAvailable !== "true") {', source)
        self.assertIn('if (!eventsScreen || eventsScreen.dataset.eoDowntimeAvailable !== "true") return;', source)
        self.assertIn('.eo-reason-action.is-pending, [data-eo-close-event].is-pending', source)
        self.assertIn('previousSelectedReason', source)
        self.assertIn('var excavatorWorkMutationGeneration = 0;', source)
        self.assertIn('mutationGeneration !== excavatorWorkMutationGeneration', source)
        self.assertGreaterEqual(source.count('invalidateExcavatorWorkRefresh();'), 2)
        self.assertNotIn('window.MobileShiftHold.bind(closeEvent', source)
        self.assertNotIn('closeEventHoldController', source)
        self.assertNotIn('Удерживайте 2 секунды, чтобы завершить простой', source)
        self.assertNotIn('function registerHoldAction', source)
        start_handler = source.index(
            'downtimeReasonButtons.forEach(function (button) {\n'
            '        button.addEventListener("click", function (event)',
        )
        start_end = source.index('var applySettings =', start_handler)
        close_handler = source.index('closeEvent.addEventListener("click", function (event)')
        close_end = source.index('startDowntimeTimer({', close_handler)
        self.assertNotIn('window.openAppConfirmDialog(', source[start_handler:start_end])
        self.assertNotIn('window.openAppConfirmDialog(', source[close_handler:close_end])
        self.assertNotIn('eo-hold-action', html)
        self.assertNotIn('data-eo-instant', html)

        backend_root = Path(__file__).resolve().parents[1]
        app_css = (backend_root / 'static' / 'css' / 'app.css').read_text(encoding='utf-8')
        shift_css = (backend_root / 'static' / 'css' / 'excavator-work-v55-shift.css').read_text(encoding='utf-8')
        downtime_css = (backend_root / 'static' / 'css' / 'mobile-downtime-unified-v1.css').read_text(encoding='utf-8')
        self.assertNotIn('.eo-hold-action', app_css)
        self.assertNotIn('.eo-hold-action', shift_css)
        self.assertIn('.eo-reason-grid .eo-reason-action', shift_css)
        self.assertIn('.mobile-shift__action--instant::before', downtime_css)
        self.assertIn('grid-template-rows: var(--ms-screen-rows) !important;', downtime_css)
        self.assertIn('grid-template-columns: repeat(2, minmax(0, 1fr)) !important;', downtime_css)
        self.assertIn('font-size: clamp(14px, min(4.4vw, 3cqh), 18px) !important;', downtime_css)
        self.assertIn('font-size: clamp(12px, min(3.55vw, 2.35cqh), 15px) !important;', downtime_css)
        self.assertIn('repeat(auto-fit, minmax(min(84px, 100%), 1fr))', downtime_css)
        self.assertIn('grid-template-columns: repeat(3, minmax(0, 1fr)) !important;', downtime_css)
        self.assertIn('font-variant-numeric: tabular-nums;', downtime_css)

    def test_excavator_three_work_tabs_share_one_adaptive_outer_frame(self):
        response = self.client.get(reverse('excavator_work'))
        html = response.content.decode('utf-8')

        self.assertEqual(html.count('mobile-work-screen'), 3)
        self.assertIn('mobile-shift mobile-work-screen', html)
        self.assertIn('mobile-work-screen mobile-face', html)
        self.assertIn('mobile-work-screen mobile-downtime', html)
        self.assertEqual(html.count('class="mobile-shift__titlebar'), 3)
        self.assertIn('class="mobile-shift__titlebar"', html)
        self.assertIn('class="mobile-shift__titlebar mobile-face__titlebar"', html)
        self.assertIn('class="mobile-shift__titlebar mobile-downtime__titlebar"', html)
        self.assertEqual(html.count('class="mobile-shift__title"'), 3)
        self.assertEqual(html.count('class="mobile-shift__update-group"'), 3)
        self.assertEqual(html.count('class="mobile-shift__actions'), 3)
        self.assertIn('class="mobile-downtime__content"', html)
        self.assertIn('/static/css/mobile-downtime-unified-v1.css', html)
        self.assertNotIn('class="eo-shift-update-button"', html)
        self.assertNotIn('runManualUpdateCheck', html)
        self.assertNotIn('data-eo-refresh-work', html)

        backend_root = Path(__file__).resolve().parents[1]
        work_tabs_css = (backend_root / 'static' / 'css' / 'mobile-downtime-unified-v1.css').read_text(encoding='utf-8')
        face_css = (backend_root / 'static' / 'css' / 'mobile-face-unified-v1.css').read_text(encoding='utf-8')
        shift_css = (backend_root / 'static' / 'css' / 'mobile-shift-unified-v1.css').read_text(encoding='utf-8')
        self.assertIn('.eo-screen.mobile-work-screen[data-eo-screen]', work_tabs_css)
        self.assertIn('grid-template-rows: var(--ms-screen-rows) !important;', work_tabs_css)
        self.assertIn('overflow: hidden !important;', work_tabs_css)
        self.assertIn('grid-template-rows: minmax(0, 1.08fr) minmax(0, .92fr) !important;', work_tabs_css)
        self.assertIn('--ms-section-pad: 5px;', shift_css)
        self.assertIn('--ms-card-pad-y: 1px;', shift_css)
        self.assertIn('--ms-summary-size: 15px;', shift_css)
        self.assertIn('block-size: 100%;', shift_css)
        self.assertIn('--eo-topbar-text-size: clamp(10px, 2.8vw, 14px);', shift_css)
        self.assertIn('.eo-topbar .eo-face-rock', shift_css)
        self.assertIn('--mobile-shift-role-header-h: var(--driver-header-h);', shift_css)
        self.assertIn('--mobile-shift-role-header-h: var(--eo-fixed-header-h);', shift_css)
        self.assertNotIn('.eo-shell[data-eo-active-tab="shift"] .eo-topbar', shift_css)
        self.assertNotIn('fitTopbarLocationText', html)
        self.assertIn('padding: 2px 6px !important;', work_tabs_css)
        self.assertIn('font-size: 26px !important;', work_tabs_css)
        self.assertIn('white-space: normal !important;', face_css)
        legacy_css = (backend_root / 'static' / 'css' / 'excavator-work-v55-shift.css').read_text(encoding='utf-8')
        final_css = (backend_root / 'static' / 'css' / 'excavator-work-v55-final.css').read_text(encoding='utf-8')
        self.assertIn('border: 0 !important;', legacy_css)
        self.assertIn('background: transparent !important;', legacy_css)
        self.assertIn('opacity: 1 !important;', legacy_css)
        self.assertNotIn('flex-basis: 24px !important;', legacy_css)
        self.assertNotIn('.eo-shell[data-eo-active-tab="trucks"] .eo-topbar-cell:first-child strong', final_css)
        self.assertIn('@media (prefers-reduced-motion: reduce)', work_tabs_css)
        self.assertIn('.mobile-downtime__reason.eo-reason-action.is-selected::after', work_tabs_css)
        self.assertIn('.mobile-downtime__reason.eo-reason-action.is-used:not(.is-selected)', work_tabs_css)
        self.assertIn('color: #ff6658 !important;', work_tabs_css)
        screen = excavator_screen_script('excavator-work-screen-v1.js')
        drag = excavator_screen_script('excavator-dashboard-drag-v1.js')
        self.assertIn('button.classList.toggle("is-used", isVisible);', screen)
        self.assertNotIn('rotate(" + tilt + "deg)', drag)
        self.assertIn('findIntersectingTarget', drag)
        self.assertIn('@keyframes eo-truck-preview-float', legacy_css)
        self.assertIn('.eo-shell.is-truck-drag-active[data-eo-active-tab="trucks"] .eo-dashboard-unload-grid', legacy_css)
        self.assertNotIn('transform: scale(1.045) !important;', legacy_css)


class DispatcherAssignmentRealtimeTests(TestCase):
    def setUp(self):
        self.dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        self.dispatcher = Employee.objects.create(
            full_name='Диспетчер тест',
            phone='79000000600',
            is_active=True,
            status=Employee.Status.ACTIVE,
        )
        self.access = EmployeeAccess.objects.create(
            employee=self.dispatcher,
            role=self.dispatcher_role,
            access_code='600000',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        EmployeeShift.objects.create(
            employee=self.dispatcher,
            shift_type='day',
            opened_at=timezone.now(),
            opened_by=self.dispatcher,
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_model = EquipmentModel.objects.create(equipment_type=truck_type, name='Самосвал тест')
        excavator_model = EquipmentModel.objects.create(equipment_type=excavator_type, name='Экскаватор тест')
        self.truck = Equipment.objects.create(
            equipment_type=truck_type,
            model=truck_model,
            garage_number='201',
            is_active=True,
        )
        self.excavator = Equipment.objects.create(
            equipment_type=excavator_type,
            model=excavator_model,
            garage_number='Э-201',
            is_active=True,
        )
        ExcavatorPlacement.objects.create(excavator=self.excavator, zone=ExcavatorPlacement.Zone.ACTIVE)
        HaulAssignment.objects.create(
            truck=self.truck,
            excavator=self.excavator,
            assigned_by=self.dispatcher,
            status=AssignmentStatus.ACCEPTED,
        )
        session = self.client.session
        session['employee_access_id'] = self.access.id
        session.save()

    def test_release_complex_emits_assignment_changed_event_without_moving_excavator(self):
        state_id = HaulAssignment.objects.get(truck=self.truck).id
        response = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({
                'action': 'release_complex',
                'excavator_id': self.excavator.id,
                'expected_assignment_states': {str(self.truck.id): state_id},
                'client_action_id': 'dispatcher-release-complex',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])
        self.assertEqual(response.json()['scheduled'], 1)
        self.assertTrue(
            HaulAssignment.objects
            .filter(
                excavator=self.excavator,
                action=HaulAssignmentAction.RELEASE,
                status=AssignmentStatus.PENDING,
                ended_at__isnull=True,
            )
            .exists()
        )
        self.assertTrue(
            ExcavatorPlacement.objects
            .filter(excavator=self.excavator, zone=ExcavatorPlacement.Zone.ACTIVE)
            .exists()
        )
        event = OperationalStateEvent.objects.filter(
            event_type='assignment_changed',
            reason='HaulAssignment:release_pending',
            payload__action='release_pending',
        ).latest('version')
        self.assertEqual(event.payload['excavator_ids'], [self.excavator.id])
        self.assertEqual(event.payload['truck_ids'], [self.truck.id])
        self.assertEqual(event.payload['truck_number'], '201')
        self.assertEqual(event.payload['target_excavator_number'], '')

    def test_dispatcher_control_renders_duplicate_active_truck_assignment_once(self):
        HaulAssignment.objects.create(
            truck=self.truck,
            excavator=self.excavator,
            assigned_by=self.dispatcher,
            status=AssignmentStatus.PENDING,
        )

        response = self.client.get(reverse('dispatcher_control'))
        content = response.content.decode('utf-8')
        truck_marker = (
            f'data-dispatcher-drag="truck" '
            f'data-equipment-card-id="{self.truck.id}" '
            f'data-equipment-id="{self.truck.id}"'
        )

        self.assertEqual(content.count(truck_marker), 1)

    def test_dispatcher_assign_truck_reuses_same_pending_action(self):
        pending = HaulAssignment.objects.create(
            truck=self.truck,
            excavator=self.excavator,
            assigned_by=self.dispatcher,
            status=AssignmentStatus.PENDING,
        )

        response = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({
                'action': 'assign',
                'truck_id': self.truck.id,
                'excavator_id': self.excavator.id,
                'expected_assignment_state_id': pending.id,
                'client_action_id': 'dispatcher-reuse-pending',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])
        active_assignments = (
            HaulAssignment.objects
            .filter(truck=self.truck, ended_at__isnull=True)
            .exclude(status=AssignmentStatus.CANCELLED)
        )
        self.assertFalse(response.json()['created'])
        self.assertEqual(active_assignments.count(), 2)
        self.assertEqual(response.json()['assignment_id'], pending.id)
        self.assertTrue(active_assignments.filter(status=AssignmentStatus.ACCEPTED).exists())
        self.assertTrue(active_assignments.filter(id=pending.id, status=AssignmentStatus.PENDING).exists())

    def test_dispatcher_assignment_retry_returns_saved_response_without_second_command(self):
        state_id = HaulAssignment.objects.get(truck=self.truck).id
        payload = {
            'action': 'release',
            'truck_id': self.truck.id,
            'expected_assignment_state_id': state_id,
            'client_action_id': 'dispatcher-release-retry',
        }

        first = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps(payload),
            content_type='application/json',
        )
        second = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps(payload),
            content_type='application/json',
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json()['deduplicated'])
        self.assertEqual(first.json()['assignment_id'], second.json()['assignment_id'])
        self.assertEqual(
            HaulAssignment.objects.filter(
                truck=self.truck,
                action=HaulAssignmentAction.RELEASE,
                status=AssignmentStatus.PENDING,
                ended_at__isnull=True,
            ).count(),
            1,
        )
        self.assertEqual(
            ShiftClientAction.objects.filter(
                action_type='dispatcher_assign_truck',
                client_action_id='dispatcher-release-retry',
            ).count(),
            1,
        )

    def test_dispatcher_rejects_same_action_id_with_different_payload(self):
        state_id = HaulAssignment.objects.get(truck=self.truck).id
        first_payload = {
            'action': 'release',
            'truck_id': self.truck.id,
            'expected_assignment_state_id': state_id,
            'client_action_id': 'dispatcher-payload-conflict',
        }
        first = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps(first_payload),
            content_type='application/json',
        )
        conflict = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({**first_payload, 'action': 'assign', 'excavator_id': self.excavator.id}),
            content_type='application/json',
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(conflict.status_code, 409)
        self.assertTrue(conflict.json()['conflict'])
        self.assertEqual(
            HaulAssignment.objects.filter(
                truck=self.truck,
                action=HaulAssignmentAction.RELEASE,
                status=AssignmentStatus.PENDING,
                ended_at__isnull=True,
            ).count(),
            1,
        )

    def test_second_stale_tab_cannot_overwrite_newer_dispatcher_assignment(self):
        state_id = HaulAssignment.objects.get(truck=self.truck).id
        other_excavator = Equipment.objects.create(
            equipment_type=self.excavator.equipment_type,
            model=self.excavator.model,
            garage_number='Э-202',
            is_active=True,
        )
        ExcavatorPlacement.objects.create(
            excavator=other_excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            loading_horizon='135',
            loading_block='1',
            work_rock_type=RockType.objects.create(name='Сульфидная руда'),
            work_dump_point=DumpPoint.objects.create(name='ККД'),
        )
        first = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({
                'action': 'assign',
                'truck_id': self.truck.id,
                'excavator_id': other_excavator.id,
                'expected_assignment_state_id': state_id,
                'client_action_id': 'dispatcher-tab-first',
            }),
            content_type='application/json',
        )
        stale = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({
                'action': 'release',
                'truck_id': self.truck.id,
                'expected_assignment_state_id': state_id,
                'client_action_id': 'dispatcher-tab-stale',
            }),
            content_type='application/json',
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()['code'], 'state_conflict')
        projected = projected_haul_assignments()[self.truck.id]
        self.assertEqual(projected.id, first.json()['assignment_id'])
        self.assertEqual(projected.excavator_id, other_excavator.id)
        self.assertEqual(projected.action, HaulAssignmentAction.ASSIGN)

    def test_repeated_realtime_fragments_keep_pending_truck_on_dispatcher_target(self):
        state_id = HaulAssignment.objects.get(truck=self.truck).id
        other_excavator = Equipment.objects.create(
            equipment_type=self.excavator.equipment_type,
            model=self.excavator.model,
            garage_number='Э-203',
            is_active=True,
        )
        ExcavatorPlacement.objects.create(
            excavator=other_excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            loading_horizon='135',
            loading_block='1',
            work_rock_type=RockType.objects.create(name='Сульфидная руда'),
            work_dump_point=DumpPoint.objects.create(name='ККД'),
        )
        moved = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({
                'action': 'assign',
                'truck_id': self.truck.id,
                'excavator_id': other_excavator.id,
                'expected_assignment_state_id': state_id,
                'client_action_id': 'dispatcher-projected-fragment',
            }),
            content_type='application/json',
        )
        self.assertEqual(moved.status_code, 200)
        pending_state_id = moved.json()['assignment_state_id']
        target_marker = (
            f'data-equipment-card-id="{self.truck.id}" '
            f'data-equipment-id="{self.truck.id}"'
        )
        target_zone_marker = f'data-assigned-zone="equipment-{other_excavator.id}"'
        old_zone_marker = f'data-assigned-zone="equipment-{self.excavator.id}"'

        full = self.client.get(reverse('dispatcher_control')).content.decode('utf-8')
        fragments = [
            self.client.get(
                reverse('dispatcher_control'),
                {'_operational_fragment': 'dispatcher'},
            ).json()['html']
            for _ in range(2)
        ]

        for html in [full, *fragments]:
            truck_tag = next(
                tag for tag in re.findall(r'<article[^>]+>', html)
                if target_marker in tag
            )
            self.assertIn(target_zone_marker, truck_tag)
            self.assertNotIn(old_zone_marker, truck_tag)
            self.assertIn(
                f'data-haul-assignment-state-id="{pending_state_id}"',
                truck_tag,
            )

    def test_bulk_release_is_atomic_when_one_visible_state_is_stale(self):
        second_truck = Equipment.objects.create(
            equipment_type=self.truck.equipment_type,
            model=self.truck.model,
            garage_number='202',
            is_active=True,
        )
        second_assignment = HaulAssignment.objects.create(
            truck=second_truck,
            excavator=self.excavator,
            assigned_by=self.dispatcher,
            status=AssignmentStatus.ACCEPTED,
        )
        first_assignment = HaulAssignment.objects.get(truck=self.truck)
        response = self.client.post(
            reverse('dispatcher_assign_truck'),
            data=json.dumps({
                'action': 'release_complex',
                'excavator_id': self.excavator.id,
                'expected_assignment_states': {
                    str(self.truck.id): first_assignment.id,
                    str(second_truck.id): second_assignment.id + 1000,
                },
                'client_action_id': 'dispatcher-bulk-stale',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(
            HaulAssignment.objects.filter(
                truck_id__in=(self.truck.id, second_truck.id),
                action=HaulAssignmentAction.RELEASE,
                ended_at__isnull=True,
            ).exists()
        )
        self.assertEqual(
            projected_haul_assignments()[self.truck.id].id,
            first_assignment.id,
        )
        self.assertEqual(
            projected_haul_assignments()[second_truck.id].id,
            second_assignment.id,
        )

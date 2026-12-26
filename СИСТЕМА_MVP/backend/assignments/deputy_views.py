import json
import re
from datetime import date, timedelta
from functools import wraps
from hashlib import sha256
from itertools import accumulate
from textwrap import wrap
from urllib.parse import quote, urlencode

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import SimpleLazyObject
from django.views.decorators.gzip import gzip_page
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST, require_safe
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.page import PageMargins

from core.production_time import business_localtime, production_day_bounds
from references.models import Equipment
from shifts.equipment_plan_groups import equipment_is_belaz_truck, equipment_is_nhl_truck
from shifts.watch_shift_changes import watch_shift_changes_for_display
from shifts.models import WatchPeriod
from rotations.employee_watch_profile_changes import watch_profiles_on_date
from users.deputy_seats import seat_holder, seat_scope
from users.watch_rules import lock_watch_rules_for_placement
from users.newcomers import newcomer_labels
from users.models import AdminActionLog, Employee, EmployeeAccess, ProductionSpecialization, Role, TemporaryWorkTransfer
from users.active_role import role_session_state
from users.role_apps import (
    APP_CONTRACT_VERSION,
    get_role_app,
    role_app_manifest_response,
    role_app_service_worker_response,
)
from users.live_monitor import application_presence_by_employee_ids, empty_application_presence
from users.work_profiles import (
    active_specializations_for_positions,
    effective_specializations_by_employee_id,
    expire_due_temporary_work_transfers,
    request_temporary_work_transfer,
)
from rotations.arrival_roster_routing import deputy_arrival_roster_routing_queue

from .crew_categories import AUXILIARY_CATEGORIES, CATEGORY_LABELS, SECONDARY_LABELS, SECONDARY_SEATS, crew_equipment_number
from .crew_history import earliest_day, editions_for_day, published_equipment
from .crew_search import placement_people_index, placement_shift_conflicts
from .crew_permissions import PlacementWatches, READ_ONLY_MESSAGE, require_current_crew
from .crew_shift_swap import swap_crew_shifts
from .crew_watch_swap import (
    can_view_return, open_watch_draft, preview_watch_swap, saved_crew,
    swap_crew_watches,
)
from .housing_crew import (
    _owns_housing_crew, can_open_housing_crew, can_transfer_housing_crew, check_housing_member, get_housing_workspace,
    housing_roster, housing_roster_with_extensions, housing_crew_url, housing_watch_preview,
    transfer_housing_watch,
)
from .deputy_scope import ALL_BRIGADES, _deputy_brigades, _deputy_extensions, _in_deputy_roster, validate_current_roster
from .tractor_transfer import move_options, move_summary, pending_moves
from .crew_excel_import import (
    CREW_EXPORT_HEADERS,
    CREW_EXPORT_TYPES,
    CREW_REPAIR_SUFFIX,
    CREW_TRUCK_TYPES,
    CrewExcelSheetChoiceRequired,
    DraftConfirmationRequired,
    EmployeeChoiceRequired,
    MAX_FILE_SIZE,
    publish_crew_excel,
    read_crew_excel,
)
from .housing_crew_excel import (
    CONFIRMATION_SALT as HOUSING_CREW_IMPORT_SALT,
    build_housing_crew_import, confirm_housing_crew_import, housing_crew_import_snapshot,
)
from .models import (
    CrewPlan, CrewPlanSlot,
    CrewPlanStatus,
    WorkShiftType,
)
from .off_equipment import blocked_off_equipment_ids
from .reserve_exports import reserve_groups, reserve_lines
from .services import (
    CREW_SLOT_POSITION_PRIMARY,
    CREW_SLOT_POSITION_SECONDARY,
    crew_bookings_on_other_equipment,
    crew_export_slots,
    crew_specialization_choices,
    eligible_crew_employee_ids,
    get_or_create_crew_draft,
    is_excavator_assistant_specialization,
    production_work_date,
    publish_crew_plan,
    update_crew_draft_slot,
)


DEPUTY_ROLE_CODE = 'deputy_mining_manager'
TARGET_ROLE_LABELS = CATEGORY_LABELS
CREW_EQUIPMENT_ICONS = {
    'driver': 'truck-green.png',
    'excavator_operator': 'excavator-green.png',
    'crew_bus': 'bus.svg',
    'crew_kdm': 'kdm.svg',
    'crew_prm': 'prm.svg',
    'crew_tractor': 'tractor.svg',
    'crew_planner': 'planner.svg',
    'crew_dozer': 'dozer.svg',
    'crew_wheel_dozer': 'wheel-dozer.svg',
    'crew_grader': 'grader.svg',
    'crew_roller': 'roller.svg',
}

DEPUTY_MANIFEST = {
    'id': '/deputy-mining-manager/',
    'name': 'Заместитель начальника горного участка',
    'short_name': 'Расстановка',
    'description': 'Рабочее место для расстановки сотрудников по технике и контроля опубликованных назначений.',
    'start_url': '/deputy-mining-manager/',
    'scope': '/deputy-mining-manager/',
    'display': 'standalone',
    'display_override': ['standalone', 'fullscreen'],
    'orientation': 'landscape',
    'background_color': '#dce4e7',
    'theme_color': '#198e55',
    'lang': 'ru',
    'categories': ['business', 'productivity'],
    'prefer_related_applications': False,
    'icons': [
        {
            'src': '/static/img/pwa/deputy-mining-manager-192.png',
            'sizes': '192x192',
            'type': 'image/png',
            'purpose': 'any',
        },
        {
            'src': '/static/img/pwa/deputy-mining-manager-512.png',
            'sizes': '512x512',
            'type': 'image/png',
            'purpose': 'any',
        },
        {
            'src': '/static/img/pwa/deputy-mining-manager-maskable-512.png',
            'sizes': '512x512',
            'type': 'image/png',
            'purpose': 'maskable',
        },
    ],
    'shortcuts': [
        {
            'name': 'Расстановка',
            'short_name': 'Расстановка',
            'url': '/deputy-mining-manager/',
            'description': 'Открыть расстановку сотрудников по технике.',
        },
        {
            'name': 'Отчёты',
            'short_name': 'Отчёты',
            'url': '/deputy-mining-manager/reports/',
            'description': 'Открыть историю опубликованных расстановок.',
        },
    ],
}

DEPUTY_SERVICE_WORKER_JS_TEMPLATE = r"""
const APP_CONTRACT_VERSION = __APP_CONTRACT_VERSION__;
const ROLE_CODE = __ROLE_CODE__;
const CACHE_PREFIX = "deputy-mining-manager-desktop-shell-";
const CACHE_NAME = __CACHE_NAME__;
const APP_SCOPE = "/deputy-mining-manager/";
const MANIFEST_URL = "/deputy-mining-manager.webmanifest";
const LEGACY_ROOT_FALLBACK_URL = "/mining-master/assignments/";
const LEGACY_CACHE_PREFIX = "mining-master-mobile-shell-";
const CORE_ASSETS = [
  MANIFEST_URL,
  "/static/css/app.css",
  "/static/css/deputy-mining-manager-v3.css",
  "/static/css/deputy-placement-phone.css",
  "/static/js/role-readonly.js",
  "/static/js/deputy-mining-manager-v3.js",
  "/static/js/deputy-placement-phone.js",
  "/static/js/deputy-people-search.js",
  "/static/js/deputy-secondary-crew.js",
  "/static/js/deputy-crew-image.js",
  "/static/js/deputy-mining-manager-pwa-v1.js",
  "/static/favicon.ico",
  "__ROLE_APP_ICONS__",
  "/static/img/equipment/truck-green.png",
  "/static/img/equipment/truck-gray.png",
  "/static/img/equipment/excavator-green.png",
  "/static/img/equipment/excavator-gray.png"
];
const STATIC_ASSET_PATHS = new Set(
  CORE_ASSETS.filter(url => url.startsWith("/static/")).map(url => url.split("?")[0])
);

async function removeCachedPlanningDocuments() {
  const cacheNames = await caches.keys();
  await Promise.all(cacheNames.map(async cacheName => {
    const cache = await caches.open(cacheName);
    const requests = await cache.keys();
    await Promise.all(requests.map(async request => {
      const url = new URL(request.url);
      if (url.origin !== self.location.origin) return;
      if (url.pathname.startsWith(APP_SCOPE)) {
        await cache.delete(request);
        return;
      }
      if (
        !cacheName.startsWith(LEGACY_CACHE_PREFIX) ||
        url.pathname !== LEGACY_ROOT_FALLBACK_URL
      ) return;
      const cachedResponse = await cache.match(request);
      if (!cachedResponse) return;
      const contentType = cachedResponse.headers.get("Content-Type") || "";
      if (!contentType.includes("text/html")) return;
      const cachedHtml = await cachedResponse.clone().text();
      if (
        cachedHtml.includes("deputy-mining-manager-screen") ||
        cachedHtml.includes("data-deputy-planning-root")
      ) {
        await cache.delete(request);
      }
    }));
  }));
}

self.addEventListener("install", event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => Promise.allSettled(
        CORE_ASSETS.map(url => cache.add(new Request(url, { cache: "reload" })))
      ))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(
        keys
          .filter(key => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME)
          .map(key => caches.delete(key))
      ))
      .then(() => removeCachedPlanningDocuments())
      .then(() => self.clients.claim())
  );
});

function offlineDocument() {
  return new Response(`<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#198e55">
  <title>Нет подключения</title>
  <style>
    *{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:#dce4e7;color:#162022;font-family:Arial,sans-serif}.offline{width:min(460px,100%);padding:28px;border:1px solid #cdd7da;border-top:5px solid #198e55;border-radius:10px;background:#f7faf9;box-shadow:0 18px 44px rgba(53,70,78,.18)}h1{margin:0 0 10px;font-size:24px}p{margin:0;color:#647277;font-size:16px;line-height:1.5}
  </style>
</head>
<body><main class="offline"><h1>Нет подключения к серверу</h1><p>Для работы с расстановкой требуется сеть. Подключитесь к интернету и откройте приложение ещё раз.</p></main></body>
</html>`, {
    status: 503,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store"
    }
  });
}

async function networkOnlyNavigation(request) {
  try {
    return await fetch(request, { cache: "no-store" });
  } catch (error) {
    return offlineDocument();
  }
}

async function networkFirst(request) {
  const cache = await caches.open(CACHE_NAME);
  try {
    const response = await fetch(request, { cache: "no-store" });
    if (response && response.ok) {
      cache.put(request, response.clone()).catch(() => undefined);
    }
    return response;
  } catch (error) {
    return (await cache.match(request)) ||
      new Response("Ресурс недоступен без сети.", {
        status: 503,
        headers: { "Content-Type": "text/plain; charset=utf-8" }
      });
  }
}

function canonicalStaticRequest(request) {
  const url = new URL(request.url);
  return new Request(`${url.origin}${url.pathname}${url.search}`, {
    method: "GET",
    credentials: "same-origin"
  });
}

async function networkFirstStatic(request) {
  const cache = await caches.open(CACHE_NAME);
  const cacheKey = canonicalStaticRequest(request);
  try {
    const response = await fetch(request, { cache: "no-store" });
    if (response && response.ok) {
      cache.put(cacheKey, response.clone()).catch(() => undefined);
    }
    return response;
  } catch (error) {
    return (await cache.match(cacheKey)) ||
      new Response("Ресурс недоступен без сети.", {
        status: 503,
        headers: { "Content-Type": "text/plain; charset=utf-8" }
      });
  }
}

self.addEventListener("fetch", event => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (request.mode === "navigate" && url.pathname.startsWith(APP_SCOPE)) {
    event.respondWith(networkOnlyNavigation(request));
    return;
  }
  if (url.pathname === MANIFEST_URL) {
    event.respondWith(networkFirst(request));
    return;
  }
  if (STATIC_ASSET_PATHS.has(url.pathname)) {
    event.respondWith(networkFirstStatic(request));
  }
});

self.addEventListener("message", event => {
  if (!event.data) return;
  if (event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
  if (event.data.type === "GET_VERSION") {
    const payload = {
      version: CACHE_NAME,
      appContractVersion: APP_CONTRACT_VERSION,
      shellVersion: CACHE_NAME,
      roleCode: ROLE_CODE
    };
    if (event.ports && event.ports[0]) {
      event.ports[0].postMessage(payload);
    } else if (event.source) {
      event.source.postMessage(payload);
    }
  }
});
"""


def _deputy_service_worker_script():
    app = get_role_app(DEPUTY_ROLE_CODE)
    replacements = {
        '__APP_CONTRACT_VERSION__': json.dumps(APP_CONTRACT_VERSION),
        '__ROLE_CODE__': json.dumps(app.role_code),
        '__CACHE_NAME__': json.dumps(app.shell_version),
    }
    script = DEPUTY_SERVICE_WORKER_JS_TEMPLATE
    for placeholder, value in replacements.items():
        script = script.replace(placeholder, value)
    return script


def deputy_seat_transaction(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.method != 'POST' or kwargs.get('workspace', 'deputy') != 'deputy':
            return view(request, *args, **kwargs)
        with transaction.atomic():
            return view(request, *args, **kwargs)
    return wrapped


def deputy_access_from_request(request, *, watch_required=True):
    """Доступ депутата: только действующий статус и текущее поколение сессии.

    Раньше здесь исключались лишь blocked/deactivated, поэтому доступ в статусе
    not_activated и сессия, выданная до повторного входа, продолжали открывать
    расстановку. Проверяем те же правила, что и остальные рабочие экраны.
    """
    state = role_session_state(request)
    access = state.get('access')
    if not access or not state.get('is_active'):
        return None
    if access.role.code != DEPUTY_ROLE_CODE:
        return None
    if not watch_required:
        return access
    if request.method == 'POST':
        lock_watch_rules_for_placement()
        # Seat transfer and dismissal also lock the employee first. A submitted change
        # therefore finishes under one appointment or sees the completed handover.
        Employee.objects.select_for_update(no_key=True).only('pk').get(pk=access.employee_id)
    if not _deputy_brigades(access.employee):
        raise PermissionDenied('Для работы с вахтой администратор должен назначить вам должность заместителя №1 или №2.')
    return access


def _employee_short_name(full_name):
    parts = (full_name or '').split()
    if not parts:
        return ''
    initials = ''.join(f'{part[0].upper()}.' for part in parts[1:3] if part)
    return f'{parts[0]} {initials}'.strip()


def _employee_brigade_code(employee, profiles):
    profile = profiles.get(employee.pk)
    return profile.brigade_code if profile else ''


def _application_presence_payload(presence):
    presence = presence or empty_application_presence()
    last_seen_at = presence.get('last_seen_at')
    last_seen_time = ''
    if last_seen_at:
        last_seen_time = (
            timezone.localtime(last_seen_at).strftime('%H:%M:%S')
            if hasattr(last_seen_at, 'utcoffset')
            else str(last_seen_at)
        )
    return {
        'status_code': presence.get('status_code') or 'not_registered',
        'status_label': presence.get('status_label') or 'Не подключался',
        'last_seen_at': (
            last_seen_at.isoformat()
            if last_seen_at and hasattr(last_seen_at, 'isoformat')
            else str(last_seen_at or '')
        ),
        'last_seen_time': last_seen_time,
        'client_badges': [
            {
                'kind': badge.get('kind') or '',
                'label': badge.get('label') or '',
                'version': badge.get('version') or '',
                'app_code': badge.get('app_code') or '',
                'app_label': badge.get('app_label') or '',
            }
            for badge in presence.get('client_badges', [])
            if badge.get('label')
        ],
    }


def _extension_badge_payload(extension):
    return {
        'extension_until': extension.extension_end.strftime('%d.%m.%Y') if extension else '',
        'extension_expires_at': production_day_bounds(extension.extension_end)[1].isoformat() if extension else '',
    }


def _employee_payload(employee, *, brigades, profiles, newcomers=None, presence=None, eligible_positions=None,
                      extension=None, is_reserve=False):
    if not employee:
        return None
    photo_url = ''
    if employee.photo:
        try:
            photo_url = employee.photo.url
        except ValueError:
            photo_url = ''
    initials = ''.join(part[0] for part in (employee.full_name or '').split()[:2]).upper() or '—'
    brigade_code = _employee_brigade_code(employee, profiles)
    contractor_label = (
        str(employee.contractor_organization)
        if employee.employment_type == Employee.EmploymentType.CONTRACTOR
        and employee.contractor_organization_id
        else ''
    )
    payload = {
        'in_deputy_watch': _in_deputy_roster(employee, brigades, (), profiles),
        **({'is_reserve': True} if is_reserve else {}),
        **({'newcomer': newcomers[employee.pk]} if newcomers and newcomers.get(employee.pk) else {}),
        'id': employee.id,
        'full_name': employee.full_name or '',
        'short_name': _employee_short_name(employee.full_name),
        'position_label': (
            employee.personnel_position.name
            if getattr(employee, 'personnel_position_id', None)
            else employee.position or ''
        ),
        'personnel_number': employee.personnel_number or '',
        'phone': employee.phone or '',
        'photo_url': photo_url,
        'initials': initials,
        'status_label': employee.get_status_display(),
        'can_change_off_equipment': (
            employee.is_active and employee.status == Employee.Status.ACTIVE and not employee.is_protected
            and (bool(extension) or _in_deputy_roster(employee, brigades, (), profiles))
        ),
        'employment_type': employee.employment_type,
        'employment_label': employee.get_employment_type_display(),
        'contractor_label': contractor_label,
        'contractor_access_until_label': (
            employee.contractor_access_until.strftime('%d.%m.%Y')
            if employee.contractor_access_until else ''
        ),
        'rotation_label': (
            (profiles[employee.pk].schedule_name or employee.rotation) if employee.pk in profiles else ''
        ),
        **_extension_badge_payload(extension),
        'brigade_code': brigade_code,
        'brigade_label': f'Бригада {brigade_code}' if brigade_code else 'Не указана',
        'search': f'{employee.full_name} {employee.personnel_number} {contractor_label}'.strip().lower(),
        'presence': _application_presence_payload(presence),
    }
    if eligible_positions is not None:
        payload['eligible_positions'] = list(eligible_positions)
    return payload


def _secondary_eligible_employee_ids(role_code, primary_employee_ids=None):
    if role_code not in SECONDARY_SEATS:
        return set()
    if primary_employee_ids is None:
        primary_employee_ids = eligible_crew_employee_ids(role_code)
    if SECONDARY_SEATS[role_code] == 'trainee':
        return primary_employee_ids
    employees = (
        Employee.objects.filter(
            Employee.work_eligibility_q(),
            is_active=True,
            status=Employee.Status.ACTIVE,
        )
        .exclude(id__in=primary_employee_ids)
        .select_related('base_specialization')
        .order_by('id')
    )
    return primary_employee_ids | {
        employee_id
        for employee_id, specialization in effective_specializations_by_employee_id(
            employees, infer_from_position=True,
        ).items()
        if is_excavator_assistant_specialization(specialization)
    }


def _role_from_request(request):
    role_code = request.GET.get('role') or request.POST.get('role') or 'driver'
    if role_code not in TARGET_ROLE_LABELS:
        role_code = 'driver'
    return get_object_or_404(Role, code=role_code, is_active=True)


def _work_date_from_request(request, *, allow_future=False):
    current_date = production_work_date()
    raw_value = request.GET.get('date', '').strip()
    if not raw_value:
        return current_date
    try:
        selected_date = date.fromisoformat(raw_value)
    except ValueError:
        return current_date
    return selected_date if allow_future else min(selected_date, current_date)


def _slot_employee_issue(
    employee,
    eligible_employee_ids,
    other_role_assignment_employee_ids,
    *,
    equipment,
):
    if not employee:
        return ''
    if not employee.is_active or employee.status != Employee.Status.ACTIVE:
        return 'Сотрудник неактивен'
    if not employee.contractor_access_is_valid():
        return 'Допуск подрядчика не действует'
    if employee.id not in eligible_employee_ids:
        return 'Не соответствует производственной специализации'
    if employee.id in other_role_assignment_employee_ids:
        return 'Назначен по другой роли'
    if (
        employee.employment_type == Employee.EmploymentType.CONTRACTOR
        and employee.contractor_organization_id != equipment.contractor_organization_id
    ):
        return 'Подрядчик другой организации'
    return ''


def _natural_equipment_sort_key(equipment):
    label = equipment.garage_number or str(equipment)
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r'(\d+)', label)
    )


def _crew_equipment_icon(role_code, *, active=True):
    filename = CREW_EQUIPMENT_ICONS.get(role_code)
    if not filename:
        return ''
    if not active:
        filename = filename.replace('-green.png', '-gray.png')
    return static(f'img/equipment/{filename}')


def _crew_category_navigation(work_date, *, housing=None):
    categories = []
    plans_by_category = {}
    scope = {'housing_preparation': housing} if housing else {
        'work_date': work_date, 'status__in': [CrewPlanStatus.PUBLISHED, CrewPlanStatus.DRAFT],
    }
    for item in CrewPlan.objects.filter(role__code__in=TARGET_ROLE_LABELS, **scope).select_related('role').order_by('-revision'):
        plans_by_category.setdefault((item.role.code, item.status), item)
    active_codes = set(Role.objects.filter(
        code__in=TARGET_ROLE_LABELS, is_active=True,
    ).values_list('code', flat=True))
    for role_code, label in TARGET_ROLE_LABELS.items():
        if role_code not in active_codes:
            continue
        query = urlencode({'role': role_code, 'date': work_date.isoformat()})
        published_plan = plans_by_category.get((role_code, CrewPlanStatus.PUBLISHED))
        draft_plan = plans_by_category.get((role_code, CrewPlanStatus.PREPARATION if housing else CrewPlanStatus.DRAFT))
        visible_plan = published_plan or draft_plan
        categories.append({
            'code': role_code,
            'label': label,
            'icon_url': _crew_equipment_icon(role_code),
            'url': housing_crew_url(role_code, board=housing) if housing else f'{reverse("deputy_mining_manager_placement")}?{query}',
            'status': CrewPlanStatus.PUBLISHED if published_plan else CrewPlanStatus.DRAFT,
            'status_label': 'Опубликовано' if published_plan else 'Черновик',
            'revision': visible_plan.revision if visible_plan else 1,
            'published_at_label': (
                timezone.localtime(published_plan.published_at).strftime('%d.%m.%Y %H:%M')
                if published_plan and published_plan.published_at
                else ''
            ),
        })

    return categories


def _crew_excel_equipment(equipment, role_code, *, include_contractors=False):
    if not include_contractors and (not equipment.is_own or equipment.contractor_organization_id):
        return False
    # Match the two test machines by category and complete number, never by a numeric suffix.
    number = re.sub(r'[\s№.‐‑–—-]+', '', crew_equipment_number(equipment).upper())
    if role_code == 'excavator_operator':
        return number not in {'99', 'ЭКС99', 'ЭКСКАВАТОР99'}
    if role_code == 'driver':
        return number not in {'ТЕСТ1', 'TEST1', 'САМОСВАЛТЕСТ1'}
    return True


def _crew_excel_type(role_code, equipment):
    if role_code != 'driver':
        return CREW_EXPORT_TYPES[role_code]
    belaz = equipment_is_belaz_truck(equipment)
    nhl = equipment_is_nhl_truck(equipment)
    if belaz == nhl:
        return CREW_TRUCK_TYPES['other']
    return CREW_TRUCK_TYPES['belaz' if belaz else 'nhl']


def _tractor_driver_candidates(candidates, haul_drivers):
    """The personnel title controls factual search, not an app access or a frozen list of codes."""
    for employee in candidates:
        if employee.is_protected:
            continue
        position = employee.personnel_position
        title = (position.name if position else employee.position or '').strip().casefold()
        if re.match(r'^водитель\b', title):
            yield employee
        elif not position and not title and (
            employee.pk in haul_drivers or (
                employee.base_specialization and employee.base_specialization.code == 'haul_truck_driver'
            )
        ):
            yield employee


def build_crew_plan_payload(plan, *, deputy=None, for_export=False, include_contractors=False,
                            saved_slots=None, watches=None, include_draft_facts=True, export_employee_ids=None):
    from settlement.watch_arrival_transfer import transferred_project, watch_publication_context

    housing = plan.housing_preparation if plan and plan.housing_preparation_id else None
    member_ids, confirmed, extensions = housing_roster_with_extensions(housing) if housing else (None, set(), {})
    brigades = seat_scope(housing.incoming_watch_seat) if housing else _deputy_brigades(deputy)
    if not plan:
        return {
            'plan': None,
            'brigades': brigades,
            'role': None,
            'categories': [],
            'endpoints': {},
            'summary': {
                'equipment_total': 0,
                'assigned_count': 0,
                'unfilled_count': 0,
                'conflict_count': 0,
                'changed_count': 0,
            },
            'employees': [],
            'other_watch_employees': [],
            'factual_candidates': [],
            'secondary_employee_label': '',
            'rows': [],
        }

    slots = list(
        plan.slots
        .select_related(
            'equipment',
            'equipment__equipment_type',
            'equipment__model',
            'employee',
            'employee__personnel_position',
            'employee__work_schedule',
            'equipment__contractor_organization',
            'employee__contractor_organization',
            'secondary_employee',
            'secondary_employee__personnel_position',
            'secondary_employee__work_schedule',
            'secondary_employee__contractor_organization',
            'reported_employee__personnel_position',
            'reported_employee__base_specialization',
        )
        .order_by('equipment__garage_number', 'shift_type')
    ) if plan.pk else []
    returning = saved_slots is not None
    if returning:
        slots = saved_slots
    watch_read_only = False
    project = None
    if not (returning or for_export):
        if housing:
            watch_read_only = not _owns_housing_crew(deputy, housing)
        elif plan.status == CrewPlanStatus.DRAFT:
            watches = watches or PlacementWatches.load()
            project = transferred_project(plan) if plan.pk else None
            watch_read_only = not watches.can_edit_draft(deputy, project=project, work_date=plan.work_date)
            if watch_read_only:
                brigades = seat_scope(watches.current_seat)
    if watch_read_only:
        # Project inherited crews without opening or synchronizing another watch's draft.
        slots = crew_export_slots(plan, slots)
    if for_export:
        slots = crew_export_slots(plan, slots, include_draft_facts=include_draft_facts)
        if export_employee_ids is not None:
            # Учитываем и перенесённых участников до фильтров техники, в том числе ПРМ.
            export_employee_ids.update(
                pk for slot in slots
                for pk in (slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id) if pk
            )
        slots = [
            slot for slot in slots
            if _crew_excel_equipment(slot.equipment, plan.role.code, include_contractors=include_contractors)
        ]
        if not slots:
            return {'rows': [], 'summary': {}}
    assigned_employee_ids = {
        employee_id
        for slot in slots
        for employee_id in (slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id)
        if employee_id
    }
    if not housing and not for_export and not returning and not watch_read_only:
        expire_due_temporary_work_transfers()
    eligible_employee_ids = eligible_crew_employee_ids(plan.role.code)
    secondary_eligible_employee_ids = _secondary_eligible_employee_ids(plan.role.code, eligible_employee_ids)
    all_eligible_employee_ids = eligible_employee_ids | secondary_eligible_employee_ids
    secondary_kind = SECONDARY_SEATS.get(plan.role.code)
    secondary_position_label = SECONDARY_LABELS.get(secondary_kind, '')
    other_bookings = {} if plan.status == CrewPlanStatus.SUPERSEDED else crew_bookings_on_other_equipment(plan)
    moves = pending_moves(plan) if not housing and not for_export and not watch_read_only else {}
    for pk in moves:
        other_bookings.pop(pk, None)
    other_role_assignment_employee_ids = set(other_bookings)
    today = production_work_date()
    watch_publication = watch_publication_context(plan, draft=project) if project else None
    editable = plan.status == CrewPlanStatus.DRAFT and (
        plan.work_date >= today or watch_publication and today.isoformat() <= watch_publication['ends_on']
    )
    can_publish = plan.work_date == today if not watch_publication else (
        watch_publication['starts_on'] <= today.isoformat() <= watch_publication['ends_on']
    )
    if housing:
        editable = housing.state != housing.State.ARCHIVED and plan.preparation_transferred_at is None
        can_publish = can_transfer_housing_crew(plan, housing, today) and bool(assigned_employee_ids)
    if for_export or watch_read_only:
        editable = False
    eligible_employees = []
    booked_drivers = []
    transfer_candidates = []
    factual_candidates = []
    transfer_specializations = []
    transfer_pending_employee_ids = set()
    current_watch_periods = []
    blocked_employee_ids = blocked_off_equipment_ids(max(plan.work_date, today) if housing else plan.work_date) if editable else set()
    if editable or any(slot.reported_employee_id for slot in slots):
        category = AUXILIARY_CATEGORIES.get(plan.role.code)
        specialization_filter = {'code': category.specialization} if category else {'access_role': plan.role}
        transfer_specializations = list(
            ProductionSpecialization.objects.filter(is_active=True, **specialization_filter).order_by('name')
        )
    if editable:
        eligible_employees = list(
            Employee.objects.filter(id__in=all_eligible_employee_ids if member_ids is None else all_eligible_employee_ids & member_ids)
            .select_related('personnel_position', 'work_schedule', 'contractor_organization')
            .exclude(id__in=assigned_employee_ids)
            .exclude(id__in=blocked_employee_ids)
            .exclude(id__in=other_role_assignment_employee_ids)
            .order_by('full_name')
        )
    if editable and not housing:
        transfer_pending_employee_ids = set(TemporaryWorkTransfer.objects.filter(
            status__in=[
                TemporaryWorkTransfer.Status.REQUESTED,
                TemporaryWorkTransfer.Status.APPROVED,
            ],
            effective_to__gte=timezone.localdate(),
        ).values_list('employee_id', flat=True))
        employees_with_other_specialization = list(
            Employee.objects.filter(
                Employee.work_eligibility_q(),
                is_active=True,
                status=Employee.Status.ACTIVE,
            )
            .exclude(id__in=eligible_employee_ids | blocked_employee_ids)
            .select_related('personnel_position', 'work_schedule', 'contractor_organization', 'base_specialization')
            .order_by('full_name')
        )
        transfer_candidates = [
            employee for employee in employees_with_other_specialization if employee.pk not in transfer_pending_employee_ids
        ]
        if plan.work_date <= today:
            factual_candidates = [
                employee for employee in employees_with_other_specialization
                if employee.pk not in assigned_employee_ids and employee.pk not in other_bookings
            ]
            if plan.role.code == 'crew_tractor':
                eligible_employees = list(_tractor_driver_candidates(eligible_employees, eligible_employee_ids))
                factual_candidates = list(_tractor_driver_candidates(factual_candidates, eligible_employee_ids))
                # Only expose these on a name search. A driver already on a truck
                # must never be treated as free or added to the drag-and-drop pool.
                booked_drivers = list(_tractor_driver_candidates(
                    Employee.objects.filter(
                        Employee.work_eligibility_q(plan.work_date),
                        pk__in=other_role_assignment_employee_ids - assigned_employee_ids - blocked_employee_ids,
                        is_active=True, status=Employee.Status.ACTIVE,
                    ).select_related('personnel_position', 'base_specialization').order_by('full_name', 'pk'),
                    eligible_employee_ids,
                ))
        current_watch_periods = list(
            WatchPeriod.objects.filter(
                is_active=True,
                starts_on__lte=timezone.localdate(),
                ends_on__gte=timezone.localdate(),
            ).order_by('ends_on', 'name')
        )

    slot_map = {}
    for slot in slots:
        slot_map[(slot.equipment_id, slot.shift_type)] = slot

    payload_employee_ids = set(assigned_employee_ids)
    if not for_export and not watch_read_only:
        payload_employee_ids.update(all_eligible_employee_ids)
    payload_employee_ids.update(employee.id for employee in transfer_candidates)
    payload_employee_ids.update(employee.id for employee in factual_candidates)
    payload_employee_ids.update(employee.pk for employee in booked_drivers)
    if not housing and deputy and not for_export and not returning:
        # A visitor sees the same extension badges as the receiving deputy.
        leader = seat_holder(watches.current_seat) if watch_read_only else deputy
        extensions = _deputy_extensions(leader, plan.work_date, employee_ids=payload_employee_ids, include_clerk=True)
    newcomers = {} if for_export else newcomer_labels(employee_ids=payload_employee_ids)
    profiles = watch_profiles_on_date(plan.work_date, payload_employee_ids)
    if brigades != ALL_BRIGADES:
        eligible_employees = [employee for employee in eligible_employees
                              if _in_deputy_roster(employee, brigades, extensions, profiles)]
        transfer_candidates = [employee for employee in transfer_candidates if _in_deputy_roster(employee, brigades, extensions, profiles)]
        factual_candidates = [employee for employee in factual_candidates if _in_deputy_roster(employee, brigades, extensions, profiles)]
        booked_drivers = [employee for employee in booked_drivers if _in_deputy_roster(employee, brigades, extensions, profiles)]
    truck_options = move_options(plan, {p.pk for p in booked_drivers} & eligible_employee_ids) if booked_drivers else {}
    visible_ids = assigned_employee_ids | {employee.pk for employee in eligible_employees}
    presence_by_employee = {} if for_export else application_presence_by_employee_ids(visible_ids)
    reported_employees = {
        slot.reported_employee_id: slot.reported_employee for slot in slots if slot.reported_employee_id
    }
    reported_specializations = effective_specializations_by_employee_id(
        reported_employees.values(), infer_from_position=True,
    )
    people_needing_specialization = [
        employee for employee in [*factual_candidates, *reported_employees.values()]
        if editable and not employee.base_specialization_id and employee.pk not in transfer_pending_employee_ids
        and _in_deputy_roster(employee, brigades, extensions, profiles)
    ]
    specialization_options = active_specializations_for_positions({
        employee.personnel_position_id for employee in people_needing_specialization if employee.personnel_position_id
    })
    choices_by_employee = {
        employee.pk: choices
        for employee in people_needing_specialization
        if (choices := crew_specialization_choices(employee, plan.role, specialization_options))
    }
    required_specialization = ', '.join(spec.name for spec in transfer_specializations) or plan.role.name
    required_specialization_names = {spec.pk: spec.name for spec in transfer_specializations}

    local_bookings = {}
    repeated = {}
    for slot in slots:
        location = f'{slot.equipment.equipment_type.name} {slot.equipment.garage_number}, {slot.get_shift_type_display().lower()}'
        for employee_id in (slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id):
            if not employee_id:
                continue
            if employee_id in local_bookings:
                repeated[employee_id] = f'{local_bookings[employee_id]} / {location}'
            else:
                local_bookings[employee_id] = location
    conflicting_bookings = {**other_bookings, **repeated}
    if housing:
        conflicting_bookings.update(dict.fromkeys(assigned_employee_ids - member_ids, 'Сотрудник не входит в состав этой вахты'))

    equipment_items = []
    seen_equipment_ids = set()
    for slot in slots:
        if slot.equipment_id in seen_equipment_ids:
            continue
        seen_equipment_ids.add(slot.equipment_id)
        equipment_items.append(slot.equipment)
    equipment_items.sort(key=_natural_equipment_sort_key)

    rows = []
    assigned_count = 0
    unfilled_count = 0
    conflict_count = 0
    changed_count = 0
    secondary_assigned_count = 0
    active_icon = _crew_equipment_icon(plan.role.code)
    inactive_icon = _crew_equipment_icon(plan.role.code, active=False)
    for equipment in equipment_items:
        row_slots = []
        row_attention = False
        row_conflict = False
        row_changed = False
        for shift_type, shift_label in WorkShiftType.choices:
            slot = slot_map.get((equipment.id, shift_type))
            if not slot:
                continue
            issue = _slot_employee_issue(
                slot.employee,
                eligible_employee_ids,
                other_role_assignment_employee_ids,
                equipment=equipment,
            )
            secondary_issue = _slot_employee_issue(
                slot.secondary_employee,
                secondary_eligible_employee_ids,
                other_role_assignment_employee_ids,
                equipment=equipment,
            )
            primary_booking = conflicting_bookings.get(slot.employee_id or slot.reported_employee_id)
            if primary_booking:
                issue = f'Уже в экипаже: {primary_booking}'
            if slot.secondary_employee_id in conflicting_bookings:
                secondary_issue = f'Уже в экипаже: {conflicting_bookings[slot.secondary_employee_id]}'
            if not equipment.is_active:
                issue = issue or 'Техника недоступна'
                secondary_issue = secondary_issue or (
                    'Техника недоступна' if slot.secondary_employee_id else ''
                )
            changed = (
                slot.employee_id != slot.baseline_employee_id
                or slot.reported_employee_id != slot.baseline_reported_employee_id
            )
            secondary_changed = (
                slot.secondary_employee_id != slot.baseline_secondary_employee_id
            )
            if slot.employee_id or slot.reported_employee_id:
                assigned_count += 1
            else:
                unfilled_count += 1
                row_attention = True
            if slot.secondary_employee_id:
                secondary_assigned_count += 1
            if issue:
                conflict_count += 1
                row_attention = True
                row_conflict = True
            if secondary_issue:
                conflict_count += 1
                row_attention = True
                row_conflict = True
            if changed or secondary_changed:
                changed_count += 1
                row_changed = True
            specialization_review = None
            if slot.reported_employee_id:
                reported_employee = slot.reported_employee
                spec = reported_specializations[reported_employee.id]
                personnel_position = reported_employee.personnel_position
                base_specialization = reported_employee.base_specialization
                review_issue = _slot_employee_issue(
                    reported_employee, eligible_employee_ids, other_role_assignment_employee_ids,
                    equipment=equipment,
                )
                specialization_review = {
                    'employee_id': reported_employee.pk,
                    **({'newcomer': newcomers[reported_employee.pk]} if newcomers.get(reported_employee.pk) else {}),
                    **_extension_badge_payload(extensions.get(reported_employee.pk)),
                    'position': (
                        personnel_position.name if personnel_position else reported_employee.position
                    ),
                    'base': base_specialization.name if base_specialization else '',
                    'current': spec.name if spec else '',
                    'suggested': required_specialization_names.get(personnel_position.default_specialization_id, '')
                    if personnel_position and not spec else '',
                    'required': required_specialization,
                    'issue': review_issue,
                    'warning': review_issue == 'Не соответствует производственной специализации',
                    'can_assign': editable and not review_issue,
                    'can_change_off_equipment': (
                        editable and reported_employee.is_active and reported_employee.status == Employee.Status.ACTIVE
                        and not reported_employee.is_protected and _in_deputy_roster(reported_employee, brigades, extensions, profiles)
                    ),
                    'specialization_choices': choices_by_employee.get(reported_employee.pk, [])
                    if review_issue == 'Не соответствует производственной специализации' else [],
                }
            row_slots.append({
                'shift_type': shift_type,
                'label': 'Первая смена' if shift_type == WorkShiftType.SHIFT_1 else 'Вторая смена',
                'time_label': 'по расстановке',
                'truck_origin': moves[slot.employee_id][1].old_value if slot.employee_id in moves else '',
                'employee': _employee_payload(
                    slot.employee,
                    brigades=brigades, profiles=profiles, newcomers=newcomers,
                    presence=presence_by_employee.get(slot.employee_id),
                    extension=extensions.get(slot.employee_id),
                    eligible_positions=[
                        position
                        for position, employee_ids in (
                            (CREW_SLOT_POSITION_PRIMARY, eligible_employee_ids),
                            (CREW_SLOT_POSITION_SECONDARY, secondary_eligible_employee_ids),
                        )
                        if slot.employee_id in employee_ids
                    ],
                ),
                'secondary_employee': _employee_payload(
                    slot.secondary_employee,
                    brigades=brigades, profiles=profiles, newcomers=newcomers,
                    presence=presence_by_employee.get(slot.secondary_employee_id),
                    extension=extensions.get(slot.secondary_employee_id),
                    eligible_positions=[
                        position
                        for position, employee_ids in (
                            (CREW_SLOT_POSITION_PRIMARY, eligible_employee_ids),
                            (CREW_SLOT_POSITION_SECONDARY, secondary_eligible_employee_ids),
                        )
                        if slot.secondary_employee_id in employee_ids
                    ],
                ),
                'reported_name': slot.reported_employee.full_name if slot.reported_employee_id else '',
                'reported_in_deputy_watch': bool(slot.reported_employee_id and _in_deputy_roster(
                    slot.reported_employee, brigades, extensions, profiles,
                )),
                'specialization_review': specialization_review,
                'secondary_label': secondary_position_label,
                'changed': changed,
                'secondary_changed': secondary_changed,
                'conflict': bool(issue),
                'secondary_conflict': bool(secondary_issue),
                'issue': issue,
                'secondary_issue': secondary_issue,
            })
        number = crew_equipment_number(equipment)
        in_repair = equipment.is_active and equipment.is_in_repair
        status_label = 'В ремонте' if in_repair else ('' if equipment.is_active else 'Недоступна')
        rows.append({
            'equipment': {
                'id': equipment.id,
                'label': number,
                'type_label': (_crew_excel_type(plan.role.code, equipment) if for_export
                               else equipment.equipment_type.name),
                'model_label': equipment.model.name if equipment.model_id else '',
                'icon_url': active_icon if equipment.is_active else inactive_icon,
                'is_active': equipment.is_active,
                'is_in_repair': in_repair,
                'status_label': status_label,
                'serial_number': equipment.vin or '',
                'ownership_label': 'Собственная' if equipment.is_own else 'Подрядная',
            },
            'attention': row_attention,
            'conflict': row_conflict,
            'changed': row_changed,
            'search': ' '.join([
                status_label,
                equipment.equipment_type.name,
                equipment.garage_number or '',
                equipment.model.name if equipment.model_id else '',
                *[item['employee']['full_name'] for item in row_slots if item['employee']],
                *[item['reported_name'] for item in row_slots if item['reported_name']],
                *[
                    item['secondary_employee']['full_name']
                    for item in row_slots
                    if item['secondary_employee']
                ],
            ]).lower(),
            'slots': row_slots,
        })

    summary = {
        'equipment_total': len(rows),
        'assigned_count': assigned_count,
        'secondary_assigned_count': secondary_assigned_count,
        'unfilled_count': unfilled_count,
        'conflict_count': conflict_count,
        'changed_count': changed_count,
    }
    if for_export:
        return {'rows': rows, 'summary': summary}

    reserve_ids = set()
    if editable and not housing and plan.work_date == today:
        from .reserve import available_reserve_ids
        reserve_ids = available_reserve_ids(today, [employee.pk for employee in eligible_employees])
    factual_specializations = effective_specializations_by_employee_id(factual_candidates, infer_from_position=True)
    brigade_filters = list(ALL_BRIGADES)
    if brigades != ALL_BRIGADES:
        visible = [*eligible_employees, *(person for slot in slots
                                         for person in (slot.employee, slot.secondary_employee) if person)]
        brigade_filters = sorted({
            number for person in visible
            if _in_deputy_roster(person, brigades, (), profiles)
            if (number := _employee_brigade_code(person, profiles)) in ALL_BRIGADES
        })
    return {
        'plan': {
            'id': plan.id,
            'version': plan.version,
            'revision': plan.revision,
            'editable': bool(editable),
            'watch_read_only': watch_read_only,
            'watch_publication': watch_publication,
            'truck_moves': move_summary(plan, moves),
            'housing_preparation': housing.pk if housing else None,
            'unconfirmed': sorted((visible_ids & member_ids) - confirmed) if housing else [],
            'arrival_revision': housing.revision if housing else None,
            'arrival_url': reverse('deputy_arrival_decision', args=[housing.pk])
                           if editable and housing and housing.state == housing.State.DRAFT else '',
            'housing_state': housing.state if housing else '',
            'preparation_transferred': bool(plan.preparation_transferred_at),
            'status': plan.status,
            'work_date': plan.work_date.isoformat(),
            'work_date_label': plan.work_date.strftime('%d.%m.%Y'),
            'updated_at_label': timezone.localtime(plan.updated_at).strftime('%H:%M') if plan.updated_at else '',
        },
        'role': {
            'code': plan.role.code,
            'label': plan.role.name,
            'category_label': TARGET_ROLE_LABELS.get(plan.role.code, plan.role.name),
            'supports_secondary': bool(secondary_kind),
            'secondary_kind': secondary_kind,
            'primary_label': 'Водитель' if plan.role.code in {
                'driver', 'crew_kdm', 'crew_prm', 'crew_bus', 'crew_tractor',
            } else 'Машинист',
        },
        'brigades': brigades,
        'brigade_filters': brigade_filters,
        'categories': _crew_category_navigation(plan.work_date, housing=housing),
        'endpoints': {} if returning or watch_read_only else {
            'slot': reverse('deputy_mining_manager_slot'),
            'swap_shifts': reverse('deputy_mining_manager_swap_shifts') if (
                editable and (housing or plan.work_date >= today and not watch_publication)
            ) else '',
            'publish': reverse('deputy_mining_manager_publish') if can_publish else '',
            'off_equipment_transfer': reverse('deputy_off_equipment_transfer') if not housing and plan.work_date == today else '',
            'export': reverse('deputy_mining_manager_export', args=[plan.id]),
            'secondary': reverse('deputy_secondary_crew', args=[plan.id]),
            'temporary_transfer_request': '' if housing else reverse('deputy_mining_manager_temporary_transfer_request'),
        },
        'summary': summary,
        'employees': [
            _employee_payload(
                employee,
                is_reserve=employee.pk in reserve_ids,
                brigades=brigades, profiles=profiles, newcomers=newcomers,
                presence=presence_by_employee.get(employee.id),
                extension=extensions.get(employee.id),
                eligible_positions=[
                    position
                    for position, employee_ids in (
                        (CREW_SLOT_POSITION_PRIMARY, eligible_employee_ids),
                        (CREW_SLOT_POSITION_SECONDARY, secondary_eligible_employee_ids),
                    )
                    if employee.id in employee_ids
                ],
            )
            for employee in eligible_employees
        ],
        'other_watch_employees': [],
        'booked_drivers': [
            {
                'id': employee.pk,
                'full_name': employee.full_name,
                'brigade_code': _employee_brigade_code(employee, profiles),
                'in_deputy_watch': _in_deputy_roster(employee, brigades, (), profiles),
                'assigned_label': other_bookings[employee.pk].replace('первая смена', 'день').replace('вторая смена', 'ночь'),
                'busy': employee.pk not in truck_options,
                **truck_options.get(employee.pk, {}),
                **_extension_badge_payload(extensions.get(employee.pk)),
            }
            for employee in booked_drivers
        ],
        'factual_candidates': [
            {
                'id': employee.pk,
                'full_name': employee.full_name,
                'brigade_code': _employee_brigade_code(employee, profiles),
                'in_deputy_watch': _in_deputy_roster(employee, brigades, (), profiles),
                **({'newcomer': newcomers[employee.pk]} if newcomers and newcomers.get(employee.pk) else {}),
                'position_label': employee.personnel_position.name if employee.personnel_position_id else employee.position,
                'specialization_name': factual_specializations[employee.pk].name if factual_specializations[employee.pk] else '',
                'specialization_issue': (
                    'Специализация отличается' if factual_specializations[employee.pk]
                    else 'Специализация не указана'
                ),
                'specialization_choices': choices_by_employee.get(employee.pk, []),
                **_extension_badge_payload(extensions.get(employee.pk)),
            }
            for employee in factual_candidates
        ],
        'secondary_employee_label': secondary_position_label,
        'temporary_transfer': {
            'available': bool(
                editable
                and plan.work_date == today
                and transfer_candidates
                and transfer_specializations
                and current_watch_periods
            ),
            'candidates': [
                {
                    'id': employee.pk,
                    'full_name': employee.full_name,
                    'position_label': employee.personnel_position.name if employee.personnel_position_id else employee.position,
                    'contractor_label': str(employee.contractor_organization) if employee.contractor_organization_id else '',
                    'contractor_access_until_label': employee.contractor_access_until.strftime('%d.%m.%Y') if employee.contractor_access_until else '',
                }
                for employee in transfer_candidates
            ],
            'target_specializations': [
                {'id': specialization.id, 'name': specialization.name}
                for specialization in transfer_specializations if editable
            ],
            'watch_periods': [
                {
                    'id': period.id,
                    'label': period.name,
                    'starts_on': period.starts_on.isoformat(),
                    'ends_on': period.ends_on.isoformat(),
                    'ends_on_label': period.ends_on.strftime('%d.%m.%Y'),
                }
                for period in current_watch_periods
            ],
        },
        'rows': rows,
    }


DEPUTY_XLSX_CONTENT_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
DEPUTY_XLSX_TABLE_HEADER_ROW = 2


@never_cache
@gzip_page
@require_GET
def deputy_placement_people(request):
    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Требуется вход в расстановку.'}, status=403)
    housing_key = request.GET.get('housing', '')
    housing = get_housing_workspace(access, housing_key) if housing_key else None
    brigades = seat_scope(housing.incoming_watch_seat) if housing else _deputy_brigades(access.employee)
    people = placement_people_index(
        _work_date_from_request(request, allow_future=True),
        visible_candidate=lambda employee, extensions, profiles: _in_deputy_roster(employee, brigades, extensions, profiles),
        extension_lookup=lambda work_date, employee_ids: _deputy_extensions(
            access.employee, work_date, employee_ids=employee_ids, include_clerk=True,
        ),
        housing=housing,
    )
    return JsonResponse({'access_id': access.pk, 'people': people})


def _excel_text(value):
    text = '' if value is None else str(value)
    if text.startswith(('=', '+', '-', '@')):
        return f"'{text}"
    return text


def _crew_slot_excel_value(slot):
    primary_name = slot.get('reported_name') or (slot.get('employee') or {}).get('full_name')
    primary = _excel_text(_employee_short_name(primary_name))
    secondary = slot.get('secondary_employee')
    if not secondary:
        return primary
    label = _excel_text(slot.get('secondary_label') or 'Дополнительный участник')
    secondary_name = _excel_text(_employee_short_name(secondary.get('full_name')))
    return f"{primary}\n{label}:\n{secondary_name}".lstrip()


# Порядок общей расстановки для Excel и MAX. ПРМ остаются на экране и в списке стажёров.
CREW_REPORT_ROLES = (
    'excavator_operator', 'crew_planner', 'crew_dozer', 'crew_wheel_dozer',
    'crew_grader', 'crew_kdm', 'crew_bus', 'crew_roller', 'crew_tractor', 'driver',
)


def _crew_export_plans(plan, *, role_codes=CATEGORY_LABELS):
    """One source per requested category, in order. Never open a draft on download."""
    roles = Role.objects.filter(is_active=True, code__in=role_codes).in_bulk(field_name='code')
    roles[plan.role.code] = plan.role
    plans = CrewPlan.objects.filter(
        work_date=plan.work_date, housing_preparation_id=plan.housing_preparation_id,
        role__code__in=role_codes,
    ).select_related('role', 'housing_preparation')
    if plan.housing_preparation_id:
        plans = plans.filter(status=CrewPlanStatus.PREPARATION)
    elif plan.status == CrewPlanStatus.SUPERSEDED:
        # Only revisions already published at the instant of this archived snapshot.
        plans = plans.filter(status__in=[CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED],
                             published_at__lte=plan.published_at) if plan.published_at else plans.none()
    elif plan.status == CrewPlanStatus.PUBLISHED:
        plans = plans.filter(status=CrewPlanStatus.PUBLISHED)
    else:
        plans = plans.filter(status__in=[CrewPlanStatus.DRAFT, CrewPlanStatus.PUBLISHED])
    selected = {}
    for item in plans.order_by('-revision'):
        if item.role.code not in selected or item.status == CrewPlanStatus.DRAFT:
            selected[item.role.code] = item
    selected[plan.role.code] = plan
    # Immediately after publishing, the button points to the approved revision.
    # Fill unopened tabs from active assignments and published crews, never from unapproved edits.
    include_live = plan.status == CrewPlanStatus.PUBLISHED and plan.work_date == production_work_date()
    for code in role_codes:
        if code in selected:
            yield selected[code]
        elif code in roles and (include_live or plan.status in (CrewPlanStatus.DRAFT, CrewPlanStatus.PREPARATION)):
            yield CrewPlan(
                work_date=plan.work_date, role=roles[code], housing_preparation=plan.housing_preparation,
                status=CrewPlanStatus.PREPARATION if plan.housing_preparation_id else CrewPlanStatus.DRAFT,
            )


def _crew_export_rows(plan, *, include_contractors=False, export_employee_ids=None):
    # A truck published before a type change may still be in today's snapshot.
    # Prefer the tractor row for the same machine, never match on garage number.
    tractor_ids = set()
    roles = CREW_REPORT_ROLES
    if export_employee_ids is not None:
        roles += tuple(code for code in CATEGORY_LABELS if code not in roles)
    for source in _crew_export_plans(plan, role_codes=roles):
        payload = build_crew_plan_payload(
            source, for_export=True, include_contractors=include_contractors,
            include_draft_facts=plan.status == CrewPlanStatus.DRAFT, export_employee_ids=export_employee_ids,
        )
        if source.role.code not in CREW_REPORT_ROLES:
            continue
        if source.role.code == 'driver':
            # Stable sort keeps the board's natural garage-number order within each family.
            order = {label: rank for rank, label in enumerate(CREW_TRUCK_TYPES.values())}
            payload['rows'].sort(key=lambda row: order[row['equipment']['type_label']])
        for row in payload['rows']:
            equipment = row['equipment']
            if source.role.code == 'crew_tractor':
                tractor_ids.add(equipment['id'])
            elif source.role.code == 'driver' and equipment['id'] in tractor_ids:
                continue
            slots = {slot['shift_type']: slot for slot in row['slots']}
            yield _crew_report_row(equipment['type_label'], equipment.get('label'), equipment['is_in_repair'], slots)


def _current_reserve_groups(work_date, occupied, actor):
    from .reserve import reserve_export_rows

    watch = PlacementWatches.load()
    if not watch.can_edit_current(actor):
        return []
    return reserve_groups(reserve_export_rows(
        work_date=work_date, watch=watch, exclude_ids=occupied,
    ))


def _crew_export_data(plan, *, actor, include_contractors=False):
    # У старых редакций и подготовки следующей вахты нет снимка сегодняшнего резерва.
    current = (plan.work_date == production_work_date() and not plan.housing_preparation_id
               and plan.status in (CrewPlanStatus.DRAFT, CrewPlanStatus.PUBLISHED))
    occupied = set() if current else None
    rows = list(_crew_export_rows(plan, include_contractors=include_contractors, export_employee_ids=occupied))
    return rows, _current_reserve_groups(plan.work_date, occupied, actor) if current else []


def _crew_report_row(category, number, in_repair, slots):
    if category == CREW_EXPORT_TYPES['crew_roller'] and number == category:
        number = ''  # The unnumbered roller uses its type as the directory key.
    return {
        'type': category, 'number': _excel_text(number), 'repair': in_repair,
        'day': _crew_slot_excel_value(slots.get(WorkShiftType.SHIFT_1, {})),
        'night': _crew_slot_excel_value(slots.get(WorkShiftType.SHIFT_2, {})),
    }


def _published_report_rows(edition, *, current):
    machines = published_equipment(edition, current=current)
    order = {label: rank for rank, label in enumerate(CREW_TRUCK_TYPES.values())}
    for code in CREW_REPORT_ROLES:
        group = sorted(machines.get(code, ()), key=lambda item: (
            order.get(_crew_excel_type(code, item[0]), 0), _natural_equipment_sort_key(item[0]),
        ))
        for machine, shifts, repair in group:
            slots = {}
            for shift, (primary, partner) in shifts.items():
                slots[shift] = {
                    'employee': {'full_name': primary} if primary else None,
                    'secondary_employee': {'full_name': partner} if partner else None,
                    'secondary_label': SECONDARY_LABELS[SECONDARY_SEATS[code]],
                }
            yield _crew_report_row(_crew_excel_type(code, machine), crew_equipment_number(machine), repair, slots)


def _crew_print_seat(value):
    # MAX still consumes the original seat labels.
    return value.replace('Помощник машиниста:\n', 'Помощник: ').replace('Стажёр:\n', 'Стажёр: ')


def _crew_print_lines(value, width):
    if ' · ' in value:  # Inline crews use shrink-to-fit instead of wrapping.
        return 1
    return sum(len(wrap(line, width)) or 1 for line in value.split('\n'))


def _crew_print_layout(sheet, rows, reserve, header):
    """Balance two A4 print ranges without splitting any machine or changing the data rows."""
    margins = sheet.page_margins
    titles = sum(sheet.row_dimensions[i].height for i in range(1, header + 1))
    # Allow 1% for Excel's rounding of row heights to screen pixels. Each range fits one page.
    budget = ((297 / 25.4 - margins.top - margins.bottom) * 72 - titles) * 1.01
    seats = [(_crew_print_seat(row['day']), _crew_print_seat(row['night'])) for row in rows]
    # If two-line crews would force the print below 10.5 pt, use the spare width first.
    # Long pairs retain two lines, as do roles other than the two known inline labels.
    line_spacing = 1.28
    explicit_lines = sum(max(value.count('\n') + 1 for value in pair) for pair in seats)
    reserve_count = 1 + sum(1 for _ in reserve_lines(reserve, 56)) if reserve else 0
    compact = explicit_lines > len(rows) and (explicit_lines + reserve_count) * 10.5 * line_spacing > 2 * budget
    if compact:
        for i, pair in enumerate(seats):
            inline = tuple(re.sub(r'\n(?=(?:Стажёр|Помощник): )', ' · ', value) for value in pair)
            if all(len(value) <= 46 and '\n' not in value for value in inline):
                seats[i] = inline
    widths = (20, 6, 37, 37) if compact else (27, 7, 33, 33)
    for column, width in zip('ABCD', widths):
        sheet.column_dimensions[column].width = width
    sheet.print_title_rows = f'1:{header}'
    if not rows and not reserve:
        sheet.print_area = f'A1:D{header}'
        return seats, 13, 0, []

    # Try half-point sizes, largest first. Smaller Cyrillic text fits more letters per line.
    for half_points in range(22 if compact else 27, 9, -1):
        size = half_points / 2
        width = int(23 * 13.5 / size * widths[2] / 33)
        lines = [max(_crew_print_lines(value, width) for value in pair) for pair in seats]
        extra = [('Резерв', ''), *reserve_lines(reserve, 2 * width - 2)] if reserve else []
        types = [row['type'] for row in rows] + [label for label, _ in extra]
        profession_width = int(width * sum(widths[:2]) / widths[2])
        # A long profession is printed once, even when its names span many rows.
        for offset, (label, _) in enumerate(extra):
            repeated = offset and label == extra[offset - 1][0]
            lines.append(1 if repeated else len(wrap(label, profession_width)) or 1)
        totals = list(accumulate(lines, initial=0))
        # Keep the reserve together if it fits. Never strand its heading on page one.
        if extra and (totals[-1] - totals[len(rows)]) * size * line_spacing <= budget:
            breaks = range(1, len(rows) + 1)
        else:
            breaks = (i for i in range(1, len(lines)) if i != len(rows) + 1)
        split = min(breaks, key=lambda i: (
            abs(2 * totals[i] - totals[-1]), types[i - 1] == types[i], -i,
        ), default=len(lines))
        if len(rows) + 1 < split < len(lines) and types[split] == types[split - 1]:
            # A very large group continues on the back of the sheet with its label repeated.
            lines[split] = len(wrap(types[split], profession_width)) or 1
            totals = list(accumulate(lines, initial=0))
        page_lines = totals[split], totals[-1] - totals[split]
        if max(page_lines) * size * line_spacing <= budget:
            break

    # A reserve-only second page repeats the date, without machine or shift headings.
    reserve_page = bool(rows and extra and split >= len(rows))
    if reserve_page:
        sheet.print_title_rows = '1:1'
    areas = []
    for start, end, count in ((0, split, page_lines[0]), (split, len(lines), page_lines[1])):
        if not count:
            continue
        first = header if reserve_page and not start else header + start + 1
        areas.append(f'A{first}:D{header + end}')
        # Round cumulative positions to whole pixels (0.75 pt), not each row separately.
        # This avoids losing up to one pixel per row when a print engine rounds down.
        pixels_per_line = min(42, max(size * line_spacing, budget / count) / .75)
        previous = 0
        for i in range(start, end):
            bottom = round((totals[i + 1] - totals[start]) * pixels_per_line)
            sheet.row_dimensions[header + i + 1].height = min(409, (bottom - previous) * .75)
            previous = bottom
    sheet.print_area = areas
    return seats, size, split, extra


def build_deputy_crew_plan_workbook(plan, *, actor, include_contractors=False):
    rows, reserve = _crew_export_data(plan, actor=actor, include_contractors=include_contractors)
    return _crew_report_workbook(rows, plan.work_date, plan.get_status_display(), actor, reserve=reserve)


def _crew_report_workbook(rows, work_date, status, actor, *, time_label='', reserve=()):
    workbook = Workbook()
    workbook.properties.contentStatus = status
    workbook.properties.creator = actor.full_name or 'Пользователь'
    sheet = workbook.active
    sheet.title = 'Расстановка'
    sheet.sheet_view.showGridLines = False
    font_name = 'Times New Roman'
    heading = Font(name=font_name, size=13, bold=True)
    centered = Alignment(horizontal='center', vertical='center', shrink_to_fit=True)
    names = Alignment(horizontal='left', vertical='center', wrap_text=True, indent=1)
    inline_names = Alignment(horizontal='left', vertical='center', shrink_to_fit=True, indent=1)
    thin = Side(style='thin', color='929292')
    medium = Side(style='medium', color='202020')
    table_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    repair_fill = PatternFill('solid', fgColor='FFFFF1C4')
    sheet.merge_cells('A1:C1')
    sheet['A1'] = work_date
    sheet['A1'].number_format = '"Расстановка на "dd.mm.yyyy'
    if time_label:
        sheet['A1'].number_format += f'" · {time_label}"'
    sheet['A1'].font = Font(name=font_name, size=15, bold=True)
    sheet['A1'].alignment = Alignment(horizontal='left', vertical='center', shrink_to_fit=bool(time_label))
    sheet['D1'] = business_localtime().replace(tzinfo=None, second=0, microsecond=0)
    sheet['D1'].number_format = '"Выгружено "dd.mm.yyyy" в "hh:mm'
    sheet['D1'].font = Font(name=font_name, size=11, italic=True, color='404040')
    sheet['D1'].alignment = Alignment(horizontal='right', vertical='center')
    sheet.row_dimensions[1].height = 22

    header = DEPUTY_XLSX_TABLE_HEADER_ROW if rows or not reserve else 1
    if header == DEPUTY_XLSX_TABLE_HEADER_ROW:
        for column, label in enumerate(CREW_EXPORT_HEADERS, start=1):
            cell = sheet.cell(header, column, label)
            cell.font = heading
            cell.alignment = centered
            cell.border = table_border
        sheet.row_dimensions[header].height = 20

    data_start_row = header + 1
    _portrait_print_setup(sheet, color=any(row['repair'] for row in rows), pages_tall=1)
    seats, size, split, extra = _crew_print_layout(sheet, rows, reserve, header)
    regular = Font(name=font_name, size=size)
    bold = Font(name=font_name, size=size, bold=True)
    for index, row in enumerate(rows):
        row_index = index + data_start_row
        category = row['type']
        first = index in (0, split) or rows[index - 1]['type'] != category
        last = index + 1 in (split, len(rows)) or rows[index + 1]['type'] != category
        in_repair = row['repair']
        values = (
            category + CREW_REPAIR_SUFFIX if in_repair else category,
            row['number'], *seats[index],
        )
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row_index, column, value)
            if in_repair:
                cell.fill = repair_fill
            cell.font = bold if column == 2 else regular
            if column <= 2:
                cell.alignment = centered
            else:
                cell.alignment = inline_names if ' · ' in value else names
            cell.border = Border(
                left=medium if column == 1 else thin, right=medium if column == 4 else thin,
                top=medium if first else thin, bottom=medium if last else thin,
            )

    # Keep sorting and filters inside the original fleet table only.
    if header == DEPUTY_XLSX_TABLE_HEADER_ROW:
        sheet.freeze_panes = f'C{data_start_row}'
        sheet.auto_filter.ref = f'A{header}:D{header + len(rows)}'
    for offset, (profession, people) in enumerate(extra):
        index = len(rows) + offset
        row_index = index + data_start_row
        first = offset == 0 or index == split or profession != extra[offset - 1][0]
        last = index + 1 == split or offset + 1 == len(extra) or profession != extra[offset + 1][0]
        cells = [(1, 4, profession)] if not offset else [(1, 2, profession if first else ''), (3, 4, people)]
        for start, end, value in cells:
            cell = sheet.cell(row_index, start, _excel_text(value))
            cell.font = bold if start == 1 else regular
            cell.alignment = centered if not offset else names if start == 1 else inline_names
            cell.border = Border(
                left=medium if start == 1 else thin, right=medium if end == 4 else thin,
                top=medium if not offset or index == split else thin if first else None,
                bottom=medium if offset + 1 == len(extra) or index + 1 == split else thin if last else None,
            )
            sheet.merge_cells(start_row=row_index, end_row=row_index, start_column=start, end_column=end)
    return workbook


def _portrait_print_setup(sheet, *, color=False, pages_tall=0):
    sheet.page_setup.blackAndWhite = not color
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = sheet.ORIENTATION_PORTRAIT
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = pages_tall
    sheet.print_options.horizontalCentered = True
    sheet.page_margins = PageMargins(left=.25, right=.25, top=.35, bottom=.45, header=.15, footer=.2)


def _secondary_crew_rows(plan, deputy, housing, *, for_export=False):
    """Same saved seats as the board, without creating drafts for unopened tabs."""
    occupied = []
    for source in _crew_export_plans(plan):
        kind = SECONDARY_SEATS.get(source.role.code)
        if not kind:
            continue
        slots = list(source.slots.select_related('equipment__equipment_type', 'secondary_employee')) if source.pk else []
        for seat in crew_export_slots(source, slots):
            if for_export and not _crew_excel_equipment(seat.equipment, source.role.code):
                continue
            if seat.secondary_employee_id and seat.equipment.is_own:
                occupied.append((source.role.code, kind, seat))
    if not occupied:
        return []

    ids = {seat.secondary_employee_id for _, _, seat in occupied}
    profiles = watch_profiles_on_date(plan.work_date, ids)
    if housing:
        members, _, extensions = housing_roster_with_extensions(housing)
        brigades = seat_scope(housing.incoming_watch_seat)
    else:
        members = ids
        extensions = _deputy_extensions(deputy, plan.work_date, employee_ids=ids, include_clerk=True)
        brigades = _deputy_brigades(deputy)

    rows = []
    for role, kind, seat in occupied:
        person = seat.secondary_employee
        if person.pk not in members or not _in_deputy_roster(person, brigades, extensions, profiles):
            continue
        number = crew_equipment_number(seat.equipment)
        machine = seat.equipment.equipment_type.name
        if number and number != machine:
            machine = f'{machine} № {number}'
        rows.append({
            'id': person.pk, 'full_name': person.full_name,
            'kind': kind, 'label': SECONDARY_LABELS[kind], 'position': 'secondary',
            'role': role, 'equipment': seat.equipment_id, 'number': number,
            'machine': machine,
            'shift': seat.shift_type, 'shift_label': 'День' if seat.shift_type == WorkShiftType.SHIFT_1 else 'Ночь',
        })
    return sorted(rows, key=lambda row: (row['full_name'].casefold(), row['id'], row['shift']))


def _secondary_workbook(title, rows):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Стажёры и помощники'
    sheet.sheet_view.showGridLines = False
    sheet.merge_cells('A1:E1')
    sheet['A1'] = title
    sheet['A1'].font = Font(name='Times New Roman', size=13, bold=True)
    sheet['A1'].alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    sheet.row_dimensions[1].height = 36
    sheet.append(['№', 'ФИО', 'Роль', 'Техника', 'Смена'])
    for index, row in enumerate(rows, 1):
        sheet.append([index, _excel_text(row['full_name']), row['label'], _excel_text(row['machine']), row['shift_label']])
    line = Side(style='thin', color='000000')
    border = Border(left=line, right=line, top=line, bottom=line)
    widths = {'A': 6, 'B': 36, 'C': 19, 'D': 26, 'E': 10}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width
    for cells in sheet.iter_rows(min_row=2):
        header = cells[0].row == 2
        lines = 1 if header else 2
        for cell, width in zip(cells, widths.values()):
            cell.font = Font(name='Times New Roman', size=11, bold=header)
            cell.border = border
            cell.alignment = Alignment(horizontal='left' if cell.column == 2 and not header else 'center',
                                       vertical='center', wrap_text=True)
            lines = max(lines, 1 + len(str(cell.value)) // (width - 2))
        sheet.row_dimensions[cells[0].row].height = min(409, 6 + 16 * lines)
    sheet.freeze_panes = 'B3'
    sheet.print_title_rows = '1:2'
    sheet.print_area = f'A1:E{sheet.max_row}'
    _portrait_print_setup(sheet)
    return book


@never_cache
@require_GET
def deputy_secondary_crew(request, plan_id):
    from settlement.watch_arrival_transfer import transferred_project

    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Требуется вход в расстановку.'}, status=403)
    plan = get_object_or_404(
        CrewPlan.objects.select_related('role', 'housing_preparation'),
        pk=plan_id, role__code__in=CATEGORY_LABELS,
        status__in=[CrewPlanStatus.DRAFT, CrewPlanStatus.PREPARATION, CrewPlanStatus.PUBLISHED],
    )
    watches = PlacementWatches.load()
    housing = None
    if plan.housing_preparation_id:
        housing = get_housing_workspace(access, str(plan.housing_preparation_id))
        if plan.preparation_transferred_at or (watches.receipt and housing == watches.active):
            raise Http404
        watch = housing.incoming_watch_short_name
    else:
        if not watches.can_edit_draft(access.employee, project=transferred_project(plan), work_date=plan.work_date):
            raise Http404
        watch = watches.current_name
    groups = {'all': 'Стажёры и помощники', 'trainee': 'Стажёры', 'assistant': 'Помощники'}
    shifts = {'all': '', WorkShiftType.SHIFT_1: 'День', WorkShiftType.SHIFT_2: 'Ночь'}
    kind = request.GET.get('kind', 'all')
    shift = request.GET.get('shift', 'all')
    fmt = request.GET.get('format', 'json')
    if kind not in groups or shift not in shifts or fmt not in ('json', 'xlsx'):
        return JsonResponse({'error': 'Проверьте фильтры списка.'}, status=400)
    rows = [row for row in _secondary_crew_rows(plan, access.employee, housing, for_export=fmt == 'xlsx')
            if (kind == 'all' or row['kind'] == kind) and (shift == 'all' or row['shift'] == shift)]
    if fmt == 'json':
        return JsonResponse({'access_id': access.pk, 'rows': rows})
    title = ' · '.join(filter(None, (groups[kind], shifts[shift], watch, f'{plan.work_date:%d.%m.%Y}')))
    return _crew_excel_response(
        _secondary_workbook(title, rows), f'crew_{kind}_{shift}_{plan.work_date}.xlsx',
        f'{title.replace(" · ", "_")}.xlsx',
    )


def _deputy_crew_plan_filename(plan, *, include_contractors=False):
    status = {
        CrewPlanStatus.DRAFT: 'черновик',
        CrewPlanStatus.PREPARATION: 'подготовка',
        CrewPlanStatus.PUBLISHED: 'опубликовано',
        CrewPlanStatus.SUPERSEDED: 'архив',
    }.get(plan.status, plan.status)
    fleet = 'с_подрядчиками' if include_contractors else 'своя_техника'
    localized = f'Расстановка_{fleet}_{plan.work_date:%Y-%m-%d}_{status}.xlsx'
    scope = 'with_contractors' if include_contractors else 'own'
    ascii_name = f'crew_plan_{scope}_{plan.work_date:%Y-%m-%d}_{plan.status}.xlsx'
    return ascii_name, localized


@never_cache
@gzip_page
@require_safe
def deputy_mining_manager_placement_view(request, *, data_only=False):
    from settlement.watch_arrival_transfer import transferred_project

    access = deputy_access_from_request(request)
    if not access:
        if data_only:
            return JsonResponse({'error': 'Требуется вход в приложение замначальника.'}, status=403)
        return redirect('role_home')
    brigades = _deputy_brigades(access.employee)
    watch_scope = None if brigades == ALL_BRIGADES else brigades
    today = production_work_date()
    selected_date = _work_date_from_request(request, allow_future=True)
    requested_plan_id = request.GET.get('plan', '').strip()
    housing_key = request.GET.get('housing', '')
    return_key = request.GET.get('return_for', '')
    role = _role_from_request(request)
    shift_changes = request.GET.get('watch_shift_changes') == '1'
    plan = None
    if selected_date == today and not (return_key or housing_key or requested_plan_id or shift_changes):
        # Even opening an editable board may create a draft or synchronize its seats.
        with transaction.atomic():
            watches = PlacementWatches.load(lock=True)
            daily = CrewPlan.objects.filter(
                work_date=selected_date, role=role, status=CrewPlanStatus.DRAFT,
            ).first()
            project = transferred_project(daily) if daily else None
            if watches.can_edit_draft(access.employee, project=project, work_date=selected_date):
                plan, _ = get_or_create_crew_draft(work_date=selected_date, role=role, actor=access.employee)
            else:
                plan = daily or CrewPlan(work_date=selected_date, role=role)
    else:
        watches = PlacementWatches.load()
    active_housing, next_housing, receipt = watches.active, watches.upcoming, watches.receipt
    housing = None
    if housing_key and not requested_plan_id:
        # Only the visible next watch has a shared preview. The editor, personnel
        # directory, Excel and transfer endpoints still require the incoming seat.
        preview = next((board for board in (next_housing, active_housing if watches.awaiting_swap else None)
                        if board and str(board.pk) == housing_key), None)
        housing = preview or get_housing_workspace(access, housing_key)
    if return_key and (not receipt or str(active_housing.pk) != return_key or housing_key or requested_plan_id
                       or not can_view_return(access.employee, active_housing)):
        raise Http404
    if receipt and housing == active_housing:
        if data_only:
            return JsonResponse({'error': 'Вахты уже поменялись. Обновите расстановку.'}, status=409)
        return redirect(housing_crew_url(role.code))
    if shift_changes:
        if return_key or not (can_open_housing_crew(access, housing) if housing
                              else watches.can_edit_current(access.employee)):
            return JsonResponse({'rows': [], 'conflicts': [], 'housing_conflicts': []})
        rows = [] if housing else watch_shift_changes_for_display(selected_date, brigades=watch_scope)
        conflicts = placement_shift_conflicts(today, rows) if selected_date == today and not requested_plan_id else []
        from settlement.crew_conflicts import housing_conflicts
        issues = housing_conflicts(housing, selected_date, access.employee, brigades) if (
            not requested_plan_id and (housing or selected_date == today)
        ) else []
        return JsonResponse({'rows': rows, 'conflicts': conflicts, 'housing_conflicts': issues})
    saved_slots = None
    if return_key:
        plan, saved_slots = saved_crew(active_housing, receipt, access.employee, role)
        selected_date = plan.work_date
    elif housing:
        selected_date = housing.arrival_from
        if can_open_housing_crew(access, housing):
            plan = open_watch_draft(housing, role=role, actor=access.employee, previous=active_housing)
        else:
            plan = housing.crew_plans.filter(role=role).first() or CrewPlan(
                role=role, work_date=selected_date, housing_preparation=housing, status=CrewPlanStatus.PREPARATION,
            )
    elif requested_plan_id:
        plan = get_object_or_404(
            CrewPlan.objects.filter(
                role=role,
                status__in=[CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED],
            ),
            id=requested_plan_id,
        )
        selected_date = plan.work_date
    elif selected_date > today:
        plan = CrewPlan.objects.filter(work_date=selected_date, role=role, status=CrewPlanStatus.DRAFT).first()
    elif selected_date < today:
        plan = (
            CrewPlan.objects
            .filter(work_date=selected_date, role=role, status=CrewPlanStatus.PUBLISHED)
            .order_by('-revision')
            .first()
        )
        transferred = CrewPlan.objects.filter(work_date=selected_date, role=role, status=CrewPlanStatus.DRAFT).first()
        if transferred and transferred_project(transferred):
            plan = transferred
    payload = build_crew_plan_payload(plan, deputy=access.employee, saved_slots=saved_slots, watches=watches)
    if return_key:
        payload['plan']['return_for'] = return_key
        for category in payload['categories']:
            category.update(url=housing_crew_url(category['code']) + '&return_for=' + return_key,
                            status='saved', status_label='Сохранено', published_at_label='', revision=1)
    if not plan:
        payload['categories'] = _crew_category_navigation(selected_date)
        payload['role'] = {'code': role.code, 'label': role.name}
    if data_only:
        return JsonResponse({'payload': payload, 'access_id': access.pk,
                             'current_date': production_work_date().isoformat()})
    awaiting_swap = watches.awaiting_swap
    current_deputy_name = watches.current_name
    watch_read_only = bool(payload['plan'] and payload['plan'].get('watch_read_only'))
    source_board = housing or (active_housing if awaiting_swap else next_housing)
    other_board = next_housing if source_board == active_housing else (active_housing if awaiting_swap else None)
    return_name = active_housing.watch_leader_name(incoming=False, short=True) if receipt else ''
    return_url = housing_crew_url(role.code) + f'&return_for={active_housing.pk}' if (
        receipt and can_view_return(access.employee, active_housing)
    ) else ''
    can_exchange = bool(source_board and can_open_housing_crew(access, source_board))
    source_url = housing_crew_url(role.code, board=source_board) if source_board else ''
    other_url = housing_crew_url(role.code, board=other_board) if other_board else ''
    return render(
        request,
        'assignments/deputy_mining_manager_placement.html',
        {
            'access': access,
            'planning_payload': payload,
            'selected_role': role,
            'selected_date': selected_date,
            'current_production_date': production_work_date(),
            'housing': housing, 'current_deputy_name': current_deputy_name,
            'return_name': return_name, 'return_url': return_url, 'returning': bool(return_key),
            'source_board': source_board, 'source_placement_url': source_url, 'can_exchange': can_exchange,
            'other_board': other_board, 'other_placement_url': other_url,
            'current_placement_url': housing_crew_url(role.code),
            'placement_snapshot': bool(requested_plan_id), 'watch_read_only': watch_read_only,
            'watch_shift_changes': [] if housing or return_key or watch_read_only else watch_shift_changes_for_display(selected_date, brigades=watch_scope),
            'watch_shift_viewer': 'deputy',
        },
    )


@require_GET
def deputy_mining_manager_export_view(request, plan_id):
    access = deputy_access_from_request(request)
    if not access:
        return redirect('role_home')
    plan = get_object_or_404(
        CrewPlan.objects
        .select_related('role', 'created_by', 'updated_by', 'published_by')
        .filter(role__code__in=TARGET_ROLE_LABELS),
        id=plan_id,
    )
    if plan.housing_preparation_id:
        get_housing_workspace(access, str(plan.housing_preparation_id))
    if request.GET.get('format') == 'image':
        from settlement.watch_arrival_transfer import transferred_project

        if plan.status == CrewPlanStatus.DRAFT and not PlacementWatches.load().can_edit_draft(
            access.employee, project=transferred_project(plan), work_date=plan.work_date,
        ):
            raise Http404
        if plan.preparation_transferred_at:
            raise Http404
        # The image always uses the own-fleet export, even if a contractor flag was supplied.
        rows, reserve = _crew_export_data(plan, actor=access.employee)
        response = JsonResponse({
            'access_id': access.pk, 'plan_id': plan.pk, 'version': plan.version,
            'date': plan.work_date.strftime('%d.%m.%Y'),
            'status': plan.get_status_display(),
            'generated': business_localtime().strftime('%d.%m.%Y в %H:%M'),
            'columns': CREW_EXPORT_HEADERS,
            'rows': rows, 'reserve': reserve,
        })
        response['Cache-Control'] = 'private, no-store, max-age=0'
        return response
    include_contractors = request.GET.get('contractors') == '1'
    workbook = build_deputy_crew_plan_workbook(
        plan, actor=access.employee, include_contractors=include_contractors,
    )
    ascii_name, localized_name = _deputy_crew_plan_filename(plan, include_contractors=include_contractors)
    return _crew_excel_response(workbook, ascii_name, localized_name)


def _crew_excel_response(workbook, ascii_name, localized_name):
    response = HttpResponse(content_type=DEPUTY_XLSX_CONTENT_TYPE)
    response['Content-Disposition'] = (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(localized_name)}"
    )
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['X-Content-Type-Options'] = 'nosniff'
    workbook.save(response)
    return response


@never_cache
@require_http_methods(['GET', 'POST'])
@deputy_seat_transaction
def deputy_mining_manager_housing_import_view(request, board_id):
    access = deputy_access_from_request(request)
    if not access:
        return redirect('role_home')
    board = get_housing_workspace(access, str(board_id))
    if board.state != board.State.DRAFT:
        raise Http404
    role = _role_from_request(request)
    context = {'access': access, 'board': board, 'return_url': housing_crew_url(role.code, board=board)}
    status = 200
    if request.method == 'POST':
        try:
            upload = request.FILES.get('workbook')
            if upload is None or not upload.name.lower().endswith('.xlsx'):
                raise ValidationError('Выберите файл .xlsx с прошлой расстановкой.')
            contents = upload.read(MAX_FILE_SIZE + 1)
            sheet_name = request.POST.get('source_sheet', '')
            grouped, skipped_categories = read_crew_excel(contents, allow_export=True, sheet_name=sheet_name)
            context['source_sheet'] = sheet_name
            confirmation = request.POST.get('draft_confirmation', '')
            with transaction.atomic():
                board = get_housing_workspace(access, str(board_id), lock=bool(confirmation))
                if board.state != board.State.DRAFT:
                    raise ValidationError('Вахта уже вышла из режима подготовки. Откройте свежий план.')
                # Returning employees keep their equipment. Extensions are assigned manually.
                _, confirmed, extensions = housing_roster_with_extensions(board)
                members = confirmed - extensions.keys()
                preview = build_housing_crew_import(board, grouped, members)
                file_digest = f'{sha256(contents).hexdigest()}:{sheet_name}'
                digest = housing_crew_import_snapshot(board, access, file_digest, preview)
                context.update(preview=preview, skipped_categories=sorted(skipped_categories.items()))
                if preview['assignments']:
                    context['draft_confirmation'] = signing.dumps(digest, salt=HOUSING_CREW_IMPORT_SALT)
                if confirmation:
                    confirm_housing_crew_import(board, access, preview, snapshot=digest, confirmation=confirmation)
                    context['saved_count'] = len(preview['assignments'])
                    context.pop('draft_confirmation', None)
        except CrewExcelSheetChoiceRequired as choice:
            context['source_sheets'] = choice.names
        except ValidationError as error:
            status = 409 if getattr(error, 'code', '') == 'stale_version' else 400
            context['errors'] = error.messages
            if status != 409:
                context.pop('draft_confirmation', None)
    return render(request, 'assignments/deputy_housing_crew_import.html', context, status=status)


@require_http_methods(['GET', 'POST'])
@deputy_seat_transaction
def deputy_mining_manager_import_view(request):
    access = deputy_access_from_request(request)
    if not access:
        return redirect('role_home')
    if not PlacementWatches.load(lock=request.method == 'POST').can_edit_current(access.employee):
        raise PermissionDenied(READ_ONLY_MESSAGE)
    work_date = production_work_date()
    context = {'access': access, 'work_date': work_date}
    status = 200
    if request.method == 'POST':
        try:
            if request.POST.get('work_date') != work_date.isoformat():
                raise ValidationError('Производственные сутки изменились. Выбери файл заново.')
            upload = request.FILES.get('workbook')
            if upload is None or not upload.name.lower().endswith('.xlsx'):
                raise ValidationError('Выбери файл в формате .xlsx.')
            contents = upload.read(MAX_FILE_SIZE + 1)
            grouped, skipped = read_crew_excel(contents)
            context['skipped_categories'] = sorted(skipped.items())
            confirmation = request.POST.get('draft_confirmation', '')
            selections = {}
            for records in grouped.values():
                for record in records:
                    for position in (1, 2):
                        field = f'employee_{record.address}_{position}'
                        value = request.POST.get(field, '')
                        if value.isascii() and value.isdigit() and len(value) <= 20:
                            selections[field] = value
            context['retained_employee_selections'] = selections
            context['factual'] = request.POST.get('factual') == '1'
            publications = publish_crew_excel(
                grouped, work_date=work_date, access=access,
                file_digest=sha256(contents).hexdigest(), confirmation=confirmation, factual=context['factual'],
                selections=selections,
            )
            context['publications'] = [
                (plan, TARGET_ROLE_LABELS[plan.role.code], count)
                for plan, count in publications
            ]
            context['processed'] = True
            context.pop('retained_employee_selections', None)
            context['replaced_draft'] = bool(confirmation)
        except EmployeeChoiceRequired as review:
            status = 422
            for choice in review.choices:
                selections.pop(choice['field'], None)
            context['employee_choices'] = review.choices
            context['errors'] = review.errors
        except DraftConfirmationRequired as review:
            status = 409
            context['draft_changed'] = bool(confirmation)
            context['draft_confirmation'] = review.token
            context['draft_categories'] = [
                (TARGET_ROLE_LABELS[role_code], count) for role_code, count in review.categories
            ]
        except ValidationError as error:
            status = 400
            context['errors'] = error.messages
    response = render(
        request, 'assignments/deputy_mining_manager_import.html', context,
        status=status,
    )
    response['Cache-Control'] = 'private, no-store'
    return response


def deputy_mining_manager_manifest_view(request):
    return role_app_manifest_response(request, 'deputy_mining_manager')


def deputy_mining_manager_service_worker_view(request):
    return role_app_service_worker_response(
        request,
        DEPUTY_ROLE_CODE,
        _deputy_service_worker_script(),
    )


def _json_payload(request):
    try:
        return json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValidationError('Переданы некорректные данные.')


def _validation_response(error):
    code = getattr(error, 'code', '') or ''
    status = 409 if code in {'stale_version', 'stale_baseline', 'plan_work_date_closed'} else 400
    if code == 'watch_read_only':
        status = 403
    messages = getattr(error, 'messages', None) or [str(error)]
    return JsonResponse({'ok': False, 'error': messages[0], 'code': code}, status=status)


@require_POST
@deputy_seat_transaction
def deputy_arrival_decision(request, board_id):
    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Требуется вход в расстановку.'}, status=403)
    board = get_housing_workspace(access, str(board_id), lock=True)
    action = request.POST.get('decision')
    raw_id = request.POST.get('employee', '')
    if action not in ('confirm', 'decline', 'restore') or not re.fullmatch(r'[1-9][0-9]{0,17}', raw_id):
        return JsonResponse({'error': 'Проверьте сотрудника и решение.'}, status=400)
    if board.state != board.State.DRAFT or request.POST.get('revision') != str(board.revision):
        return JsonResponse({'error': 'План изменился. Обновите список перед решением.'}, status=409)
    pk = int(raw_id)
    candidates, confirmed = housing_roster(board, include_declined=True)
    if pk not in candidates:
        raise Http404
    previous = board.arrival_decisions.get(raw_id)
    declined = previous and previous['coming'] is False
    if pk in confirmed or bool(declined) != (action == 'restore'):
        return JsonResponse({'error': 'Состав заезда изменился. Обновите список.'}, status=409)
    if action == 'decline' and CrewPlanSlot.objects.filter(plan__housing_preparation=board).filter(
        Q(employee_id=pk) | Q(secondary_employee_id=pk) | Q(reported_employee_id=pk)
    ).exists():
        return JsonResponse({'error': 'Сначала снимите сотрудника с техники в плане заезда.'}, status=409)
    if action == 'restore':
        del board.arrival_decisions[raw_id]
    else:
        board.arrival_decisions[raw_id] = {
            'coming': action == 'confirm', 'actor': access.pk, 'at': timezone.now().isoformat(),
        }
    board.revision += 1
    board.save(update_fields=['arrival_decisions', 'revision'])
    return JsonResponse({'ok': True})


@require_POST
@gzip_page
@deputy_seat_transaction
def deputy_mining_manager_slot_view(request):
    from settlement.watch_arrival_transfer import transferred_project

    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Недостаточно прав.'}, status=403)
    try:
        payload = _json_payload(request)
        plan = get_object_or_404(CrewPlan, id=payload.get('plan_id'))
        equipment = get_object_or_404(Equipment, id=payload.get('equipment_id'))
        employee_id = payload.get('employee_id')
        employee = get_object_or_404(Employee, id=employee_id) if employee_id else None
        specialization_id = payload.get('specialization_id')
        brigades = _deputy_brigades(access.employee)
        housing = plan.housing_preparation_id
        watch = None if housing else transferred_project(plan)
        if not housing:
            require_current_crew(access.employee, project=watch, work_date=plan.work_date)

        def validate_new_employee(candidate, work_date):
            validate_current_roster(access.employee, candidate, work_date)

        def update_slot(board=None):
            def validate_housing_employee(candidate, _work_date):
                # Re-read the locked plan's roster, including approvals withdrawn since the page loaded.
                check_housing_member(candidate, board)

            validate = validate_housing_employee if board else validate_new_employee if brigades != ALL_BRIGADES else None
            return update_crew_draft_slot(
                plan=plan,
                equipment=equipment,
                shift_type=payload.get('shift_type'),
                employee=employee,
                expected_version=int(payload.get('expected_version')),
                actor=access.employee,
                position=payload.get('position') or CREW_SLOT_POSITION_PRIMARY,
                allow_factual=payload.get('factual') is True,
                truck_move=payload.get('truck_move'),
                validate_new_employee=validate,
                reserve_replacement=(int(payload['replace_person']), payload.get('replace_date'))
                if 'replace_person' in payload else None,
                reported_source=(
                    int(payload.get('source_equipment_id')), payload.get('source_shift_type')
                ) if employee and payload.get('move_reported') is True else None,
                specialization_id=int(specialization_id) if specialization_id is not None else None,
                watch_edit_until=watch.target.ends_on if watch else None,
                allow_preparation=bool(board),
            )
        if housing:
            with transaction.atomic():
                board = get_housing_workspace(access, str(housing), lock=True)
                plan = update_slot(board)
        else:
            plan = update_slot()
    except (TypeError, ValueError, ValidationError) as error:
        if isinstance(error, ValidationError):
            return _validation_response(error)
        return JsonResponse({'ok': False, 'error': 'Обновите страницу и повторите действие.'}, status=400)
    return JsonResponse({'ok': True, 'payload': build_crew_plan_payload(plan, deputy=access.employee)})


@require_POST
@deputy_seat_transaction
def deputy_mining_manager_swap_shifts_view(request):
    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Недостаточно прав.'}, status=403)
    try:
        payload = _json_payload(request)
        if not isinstance(payload, dict) or type(payload.get('preview')) is not bool:
            raise ValidationError('Обновите страницу и повторите действие.')
        plan = get_object_or_404(CrewPlan, id=payload.get('plan_id'))
        if not plan.housing_preparation_id:
            require_current_crew(access.employee)
        preview = payload['preview']
        result = swap_crew_shifts(
            plan=plan, expected_version=int(payload.get('expected_version')), access=access,
            preview=preview, versions=payload.get('versions'),
        )
    except ValidationError as error:
        return _validation_response(error)
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Обновите страницу и повторите действие.'}, status=400)
    return JsonResponse({
        'ok': True,
        'payload': result if preview else build_crew_plan_payload(result, deputy=access.employee),
    })


@never_cache
@require_http_methods(['GET', 'POST'])
@deputy_seat_transaction
def deputy_mining_manager_watch_transfer_view(request, board_id):
    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Недостаточно прав.'}, status=403)
    try:
        exchange = request.GET.get('operation') == 'swap'
        if request.method == 'GET':
            board = get_housing_workspace(access, str(board_id))
            preview = preview_watch_swap(board, access) if exchange else housing_watch_preview(board, production_work_date())
        else:
            body = _json_payload(request)
            if not isinstance(body, dict):
                raise ValidationError('Откройте обмен ещё раз.')
            # An old PWA told its user it would only create drafts.
            if exchange and body.get('publish_all') is not True:
                raise ValidationError(
                    'Обновите страницу и подтвердите публикацию всей вахты.', code='stale_version',
                )
            operation = swap_crew_watches if exchange else transfer_housing_watch
            preview = operation(board_id, access=access, snapshot=body.get('snapshot'))
    except ValidationError as error:
        return _validation_response(error)
    return JsonResponse({'ok': True, 'access_id': access.pk, 'payload': preview})


@require_POST
@deputy_seat_transaction
def deputy_mining_manager_publish_view(request):
    from settlement.watch_arrival_transfer import publish_transferred_watch, transferred_project

    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Недостаточно прав.'}, status=403)
    try:
        payload = _json_payload(request)
        plan = get_object_or_404(CrewPlan, id=payload.get('plan_id'))
        expected_version = int(payload.get('expected_version'))
        if plan.housing_preparation_id:
            transfer_housing_watch(plan.housing_preparation_id, access=access, legacy_plan={str(plan.pk): expected_version})
            return JsonResponse({'ok': True, 'payload': {
                'placement_redirect': housing_crew_url(plan.role.code),
            }})
        require_current_crew(access.employee)
        watch = transferred_project(plan)
        if watch:
            publish_transferred_watch(
                draft=watch, plan=plan, expected_version=expected_version, versions=payload.get('watch_versions'),
                access=access, brigades=_deputy_brigades(access.employee),
            )
            published_plan = plan
        else:
            published_plan = publish_crew_plan(
                plan=plan, expected_version=expected_version, actor=access.employee, actor_access=access,
                truck_moves=payload.get('truck_moves'),
            )
        next_draft, _ = get_or_create_crew_draft(
            work_date=production_work_date(),
            role=published_plan.role,
            actor=access.employee,
        )
    except (TypeError, ValueError, ValidationError) as error:
        if isinstance(error, ValidationError):
            return _validation_response(error)
        return JsonResponse({'ok': False, 'error': 'Обновите страницу и повторите действие.'}, status=400)
    next_payload = build_crew_plan_payload(next_draft, deputy=access.employee)
    # Сразу после публикации печатается именно утвержденная ревизия. Как только
    # пользователь изменит новый черновик, обычный slot-ответ вернет его URL.
    next_payload['endpoints']['export'] = reverse(
        'deputy_mining_manager_export',
        args=[published_plan.id],
    )
    publication_unchanged = published_plan.pk != plan.pk
    next_payload['publication_unchanged'] = publication_unchanged
    return JsonResponse({
        'ok': True,
        'published': not publication_unchanged,
        'payload': next_payload,
    })


@require_POST
@transaction.atomic
def deputy_mining_manager_temporary_transfer_request_view(request):
    """Submit a bounded transfer request for OUP approval from the placement screen."""
    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Недостаточно прав.'}, status=403)
    try:
        payload = _json_payload(request)
        require_current_crew(access.employee)
        plan = get_object_or_404(
            CrewPlan.objects.select_related('role'),
            id=payload.get('plan_id'),
        )
        if plan.status != CrewPlanStatus.DRAFT or plan.work_date != production_work_date():
            raise ValidationError('Запрос можно оформить только из текущего черновика расстановки.')
        employee = get_object_or_404(
            Employee.objects.select_for_update(of=('self',)).select_related('personnel_position', 'base_specialization'),
            id=payload.get('employee_id'),
        )
        if plan.housing_preparation_id:
            raise ValidationError('Изменение специализации доступно в текущей расстановке.')
        brigades = _deputy_brigades(access.employee)
        if brigades != ALL_BRIGADES:
            profiles = watch_profiles_on_date(plan.work_date, [employee.pk])
            extensions = _deputy_extensions(access.employee, plan.work_date, employee_ids=[employee.pk])
            if not _in_deputy_roster(employee, brigades, extensions, profiles):
                raise ValidationError('Сотрудник недоступен для изменения в вашей вахте.')
        specialization = get_object_or_404(
            ProductionSpecialization.objects.select_related('access_role'),
            id=payload.get('target_specialization_id'),
            is_active=True,
        )
        category = AUXILIARY_CATEGORIES.get(plan.role.code)
        valid = specialization.code == category.specialization if category else specialization.access_role_id == plan.role_id
        if not valid:
            raise ValidationError('Выберите специализацию для текущей группы техники.')
        watch_period = get_object_or_404(
            WatchPeriod,
            id=payload.get('watch_period_id'),
            is_active=True,
        )
        transfer = request_temporary_work_transfer(
            employee=employee,
            target_specialization=specialization,
            watch_period=watch_period,
            requested_by=access.employee,
            reason=(payload.get('reason') or '').strip(),
        )
        AdminActionLog.objects.create(
            actor=access.employee,
            action='Заместитель начальника: запрошен временный производственный перевод',
            action_code='deputy_temporary_transfer_requested',
            object_type='TemporaryWorkTransfer',
            object_id=str(transfer.id),
            object_repr=f'{employee.full_name} — {specialization.name}',
            old_value=(
                f'Специализация: {transfer.source_specialization or "не выбрана"}; '
                'статус: без временного перевода'
            ),
            new_value=(
                f'Специализация: {specialization.name}; '
                f'запрошен до: {transfer.effective_to:%d.%m.%Y}'
            ),
            comment=transfer.reason,
        )
    except (TypeError, ValueError, ValidationError) as error:
        if isinstance(error, ValidationError):
            return _validation_response(error)
        return JsonResponse({'ok': False, 'error': 'Проверьте выбранные данные и повторите запрос.'}, status=400)
    return JsonResponse({
        'ok': True,
        'payload': build_crew_plan_payload(plan, deputy=access.employee),
    })


def _recent_publications():
    publications = list(
        CrewPlan.objects
        .filter(status__in=[CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED])
        .select_related('role', 'published_by')
        .annotate(
            slot_count=Count('slots'),
            assigned_count=Count('slots', filter=Q(slots__employee__isnull=False) | Q(slots__reported_employee__isnull=False)),
        )
        .order_by('-work_date', '-revision')[:30]
    )
    for publication in publications:
        publication.work_date_label = publication.work_date.strftime('%d.%m.%Y')
        publication.published_at_label = (
            timezone.localtime(publication.published_at).strftime('%d.%m.%Y %H:%M')
            if publication.published_at
            else '—'
        )
        publication.published_by_label = (
            publication.published_by.full_name
            if publication.published_by
            else 'Система'
        )
        publication.status_label = publication.get_status_display()
        publication.url = (
            f'{reverse("deputy_mining_manager_placement")}?' +
            urlencode({
                'role': publication.role.code,
                'date': publication.work_date.isoformat(),
                'plan': publication.id,
            })
        )
    return publications


@never_cache
@require_GET
def deputy_mining_manager_reports_view(request):
    access = deputy_access_from_request(request, watch_required=False)
    if not access:
        return redirect('role_home')
    template = 'reports/deputy_mining_manager_reports.html'
    allowed = bool(_deputy_brigades(access.employee))
    fmt = request.GET.get('format', '')
    if not allowed or request.GET.get('section') == 'publications':
        if fmt:
            raise PermissionDenied
        # Keep the existing publications index accessible to observers.
        return render(request, template, {
            'access': access, 'publications': _recent_publications(), 'show_publications': True,
            'history_allowed': allowed,
        })
    if fmt not in ('', 'fragment', 'image', 'xlsx'):
        raise Http404
    now = timezone.now()
    today = production_work_date(now)
    try:
        day = date.fromisoformat(request.GET.get('date', today.isoformat()))
    except ValueError:
        return HttpResponse('Проверьте дату расстановки.', status=400)
    if day.year < 1900 or day > today:
        return HttpResponse('Выберите прошедшие или текущие производственные сутки.', status=400)
    editions = editions_for_day(day, CREW_REPORT_ROLES, now=now, include_equipment=_crew_excel_equipment)
    key = request.GET.get('at', '')
    selected = next((item for item in editions if item.key == key), None)
    if not selected:
        return HttpResponse('Версия недоступна. Выберите дату заново.', status=409)
    current = day == today and not key
    rows = list(_published_report_rows(selected, current=current))
    reserve = []
    if current and rows:
        seats = CrewPlanSlot.objects.filter(plan_id__in=selected.plans.values()).order_by().values_list(
            'employee_id', 'reported_employee_id', 'secondary_employee_id',
        )
        reserve = _current_reserve_groups(day, {pk for slot in seats for pk in slot if pk}, access.employee)
    params = {'date': day.isoformat()}
    if key:
        params['at'] = key
    version = sha256(json.dumps(
        [access.pk, params, selected.watch, selected.plans, rows, reserve], sort_keys=True,
    ).encode()).hexdigest()
    params['snapshot'] = version
    label = selected.label if len(editions) > 1 else ''
    status = ' · '.join(filter(None, [selected.watch or 'Опубликовано', label]))
    if fmt in ('xlsx', 'image'):
        if not rows:
            raise Http404
        if request.GET.get('snapshot') != version:
            return HttpResponse('Расстановка изменилась. Обновите отчёт.', status=409)
        if fmt == 'image':
            return JsonResponse({
                'access_id': access.pk, 'plan_id': day.isoformat(), 'version': version,
                'date': day.strftime('%d.%m.%Y'), 'status': status,
                'generated': business_localtime(now).strftime('%d.%m.%Y в %H:%M'),
                'columns': CREW_EXPORT_HEADERS, 'rows': rows, 'reserve': reserve,
            })
        workbook = _crew_report_workbook(rows, day, status, access.employee, time_label=label, reserve=reserve)
        suffix = f'_{key}' if key else ''
        return _crew_excel_response(
            workbook, f'crew_{day.isoformat()}{suffix}.xlsx', f'Расстановка_{day:%d.%m.%Y}{suffix}.xlsx',
        )

    previous_type = None
    for row in rows:
        row['first'] = row['type'] != previous_type
        previous_type = row['type']
        row['shifts'] = []
        for shift in ('day', 'night'):
            lines = _crew_print_seat(row[shift]).splitlines()
            partner = lines.pop() if lines and lines[-1].startswith(('Помощник:', 'Стажёр:')) else ''
            row['shifts'].append({'main': lines[0] if lines else '', 'partner': partner})
    context = {
        'access': access, 'history_allowed': True, 'today': today, 'day': day,
        'previous': day - timedelta(days=1), 'following': day + timedelta(days=1) if day < today else None,
        'selected': selected, 'editions': editions, 'rows': rows, 'version': version,
        'published': business_localtime(selected.published) if selected.published else None,
        'carried_from': production_work_date(selected.published) if selected.published and not key else None,
        'export_url': reverse('deputy_mining_manager_reports') + '?' + urlencode(params),
        'first_day': earliest_day(CREW_REPORT_ROLES, now) if not selected.plans else None,
    }
    if fmt == 'fragment':
        return render(request, 'reports/includes/deputy_crew_history.html', context)
    # Keep the existing context contract without counting slots for the
    # separate publications tab on every visit to the date report.
    context['publications'] = SimpleLazyObject(_recent_publications)
    return render(request, template, context)


@require_GET
def deputy_mining_manager_arrival_roster_routing_view(request):
    access = deputy_access_from_request(request)
    if not access:
        return redirect('role_home')
    return render(
        request,
        'assignments/deputy_mining_manager_arrival_roster_routing.html',
        {
            'access': access,
            'routing_queue': deputy_arrival_roster_routing_queue(deputy=access.employee),
        },
    )

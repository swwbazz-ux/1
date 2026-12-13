import json
from collections import Counter
import re
from datetime import date
from functools import wraps
from hashlib import sha256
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
from django.views.decorators.gzip import gzip_page
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST, require_safe
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.page import PageMargins

from core.production_time import production_day_bounds
from references.models import Equipment
from shifts.watch_shift_changes import watch_shift_changes_for_display
from shifts.models import WatchPeriod
from rotations.employee_watch_profile_changes import watch_profiles_on_date
from users.schedule_watches import belongs_to_deputy_watch
from users.deputy_seats import seat_holder, seat_scope
from users.watch_rules import lock_watch_rules_for_placement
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

from .crew_categories import AUXILIARY_CATEGORIES, CATEGORY_LABELS, crew_equipment_number
from .crew_search import placement_people_index, placement_shift_conflicts
from .crew_shift_swap import swap_crew_shifts
from .housing_crew import (
    can_open_housing_crew, can_transfer_housing_crew, check_housing_member, get_housing_workspace,
    housing_roster, housing_crew_url, housing_watch_preview, housing_workspaces, open_housing_crew,
    transfer_housing_watch,
)
from .deputy_scope import ALL_BRIGADES, _deputy_brigades, _deputy_extensions, _in_deputy_roster
from .crew_excel_import import (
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
from .services import (
    CREW_SLOT_POSITION_PRIMARY,
    CREW_SLOT_POSITION_SECONDARY,
    crew_bookings_on_other_equipment,
    crew_export_slots,
    crew_specialization_choices,
    eligible_crew_employee_ids,
    employee_matches_work_role,
    get_or_create_crew_draft,
    is_excavator_assistant_specialization,
    production_work_date,
    publish_crew_plan,
    update_crew_draft_slot,
)


DEPUTY_ROLE_CODE = 'deputy_mining_manager'
TARGET_ROLE_LABELS = CATEGORY_LABELS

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
  "/static/js/role-readonly.js",
  "/static/js/deputy-mining-manager-v3.js",
  "/static/js/deputy-people-search.js",
  "/static/js/deputy-mining-manager-pwa-v1.js",
  "/static/favicon.ico",
  "/static/img/pwa/deputy-mining-manager-180.png",
  "/static/img/pwa/deputy-mining-manager-192.png",
  "/static/img/pwa/deputy-mining-manager-512.png",
  "/static/img/pwa/deputy-mining-manager-maskable-512.png",
  "/static/img/equipment/truck-green.png",
  "/static/img/equipment/truck-gray.png",
  "/static/img/equipment/excavator-green.png",
  "/static/img/equipment/excavator-gray.png"
];
const STATIC_ASSET_PATHS = new Set(
  CORE_ASSETS.filter(url => url.startsWith("/static/"))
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


def _employee_short_name(employee):
    parts = (employee.full_name or '').split()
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


def _employee_payload(employee, *, brigades, profiles, presence=None, eligible_positions=None, extension=None):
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
        'id': employee.id,
        'full_name': employee.full_name or '',
        'short_name': _employee_short_name(employee),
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
        'extension_until': extension.extension_end.strftime('%d.%m.%Y') if extension else '',
        'extension_expires_at': production_day_bounds(extension.extension_end)[1].isoformat() if extension else '',
        'brigade_code': brigade_code,
        'brigade_label': f'Бригада {brigade_code}' if brigade_code else 'Не указана',
        'search': f'{employee.full_name} {employee.personnel_number} {contractor_label}'.strip().lower(),
        'presence': _application_presence_payload(presence),
    }
    if eligible_positions is not None:
        payload['eligible_positions'] = list(eligible_positions)
    return payload


def _secondary_eligible_employee_ids(role_code, primary_employee_ids=None):
    if role_code not in {'driver', 'excavator_operator'}:
        return set()
    if primary_employee_ids is None:
        primary_employee_ids = eligible_crew_employee_ids(role_code)
    if role_code == 'driver':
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


def build_crew_plan_payload(plan, *, deputy=None, for_export=False):
    from settlement.watch_arrival_transfer import watch_publication_context

    housing = plan.housing_preparation if plan and plan.housing_preparation_id else None
    member_ids, confirmed = housing_roster(housing) if housing else (None, set())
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
    if for_export:
        slots = crew_export_slots(plan, slots)
        if not slots:
            return {'rows': [], 'summary': {}}
    assigned_employee_ids = {
        employee_id
        for slot in slots
        for employee_id in (slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id)
        if employee_id
    }
    if not housing and not for_export:
        expire_due_temporary_work_transfers()
    eligible_employee_ids = eligible_crew_employee_ids(plan.role.code)
    secondary_eligible_employee_ids = _secondary_eligible_employee_ids(plan.role.code, eligible_employee_ids)
    all_eligible_employee_ids = eligible_employee_ids | secondary_eligible_employee_ids
    secondary_position_label = 'Стажёр' if plan.role.code == 'driver' else 'Помощник или стажёр'
    other_bookings = {} if plan.status == CrewPlanStatus.SUPERSEDED else crew_bookings_on_other_equipment(plan)
    other_role_assignment_employee_ids = set(other_bookings)
    today = production_work_date()
    watch_publication = None if housing or for_export else watch_publication_context(plan)
    editable = plan.status == CrewPlanStatus.DRAFT and (
        plan.work_date >= today or watch_publication and today.isoformat() <= watch_publication['ends_on']
    )
    can_publish = plan.work_date == today if not watch_publication else (
        watch_publication['starts_on'] <= today.isoformat() <= watch_publication['ends_on']
    )
    if housing:
        editable = housing.state != housing.State.ARCHIVED and plan.preparation_transferred_at is None
        can_publish = can_transfer_housing_crew(plan, housing, today) and bool(assigned_employee_ids)
    if for_export:
        editable = False  # Printed rows need no picker, transfer forms, or online presence.
    eligible_employees = []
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
        factual_candidates = [
            employee for employee in employees_with_other_specialization
            if employee.pk not in assigned_employee_ids and employee.pk not in other_bookings
        ]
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
    if not for_export:
        payload_employee_ids.update(all_eligible_employee_ids)
    payload_employee_ids.update(employee.id for employee in transfer_candidates)
    payload_employee_ids.update(employee.id for employee in factual_candidates)
    watch_deputy = seat_holder(housing.incoming_watch_seat) if housing else deputy
    extensions = _deputy_extensions(
        watch_deputy, plan.work_date, employee_ids=payload_employee_ids,
    ) if watch_deputy and not for_export else {}
    profiles = watch_profiles_on_date(plan.work_date, payload_employee_ids)
    if brigades != ALL_BRIGADES:
        eligible_employees = [employee for employee in eligible_employees
                              if _in_deputy_roster(employee, brigades, extensions, profiles)]
        transfer_candidates = [employee for employee in transfer_candidates if _in_deputy_roster(employee, brigades, extensions, profiles)]
        factual_candidates = [employee for employee in factual_candidates if _in_deputy_roster(employee, brigades, extensions, profiles)]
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
    icon_prefix = {'driver': 'truck', 'excavator_operator': 'excavator'}.get(plan.role.code)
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
            secondary_label = secondary_position_label
            if slot.secondary_employee_id and plan.role.code == 'excavator_operator':
                secondary_label = (
                    'Стажёр'
                    if slot.secondary_employee_id in eligible_employee_ids
                    or employee_matches_work_role(slot.secondary_employee, plan.role, infer_from_position=True)
                    else 'Помощник машиниста'
                )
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
                'employee': _employee_payload(
                    slot.employee,
                    brigades=brigades, profiles=profiles,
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
                    brigades=brigades, profiles=profiles,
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
                'secondary_label': secondary_label,
                'changed': changed,
                'secondary_changed': secondary_changed,
                'conflict': bool(issue),
                'secondary_conflict': bool(secondary_issue),
                'issue': issue,
                'secondary_issue': secondary_issue,
            })
        number = crew_equipment_number(equipment)
        is_robot = plan.role.code == 'driver' and number.lstrip('0') == '53'
        status_label = '' if equipment.is_active else 'Недоступна'
        rows.append({
            'equipment': {
                'id': equipment.id,
                'label': f'{number} · Робот' if is_robot else number,
                'is_robot': is_robot,
                'type_label': equipment.equipment_type.name,
                'model_label': equipment.model.name if equipment.model_id else '',
                'icon_url': static(f'img/equipment/{icon_prefix}-{"green" if equipment.is_active else "gray"}.png') if icon_prefix else '',
                'is_active': equipment.is_active,
                'status_label': status_label,
                'serial_number': equipment.vin or '',
                'ownership_label': 'Собственная' if equipment.is_own else 'Подрядная',
            },
            'attention': row_attention,
            'conflict': row_conflict,
            'changed': row_changed,
            'search': ' '.join([
                'Робот' if is_robot else '',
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
            'watch_publication': watch_publication,
            'housing_preparation': housing.pk if housing else None,
            'unconfirmed': sorted((visible_ids & member_ids) - confirmed) if housing else [],
            'arrival_revision': housing.revision if housing else None,
            'arrival_url': reverse('deputy_arrival_decision', args=[housing.pk])
                           if housing and housing.state == housing.State.DRAFT else '',
            'housing_state': housing.state if housing else '',
            'preparation_transferred': bool(plan.preparation_transferred_at),
            'status': plan.status,
            'work_date': plan.work_date.isoformat(),
            'work_date_label': plan.work_date.strftime('%d.%m.%Y'),
            'updated_at_label': timezone.localtime(plan.updated_at).strftime('%H:%M'),
        },
        'role': {
            'code': plan.role.code,
            'label': plan.role.name,
            'category_label': TARGET_ROLE_LABELS.get(plan.role.code, plan.role.name),
            'supports_secondary': plan.role.code not in AUXILIARY_CATEGORIES,
            'primary_label': 'Водитель' if plan.role.code in {'driver', 'crew_kdm', 'crew_prm', 'crew_bus'} else 'Машинист',
        },
        'brigades': brigades,
        'brigade_filters': brigade_filters,
        'categories': _crew_category_navigation(plan.work_date, housing=housing),
        'endpoints': {
            'slot': reverse('deputy_mining_manager_slot'),
            'swap_shifts': reverse('deputy_mining_manager_swap_shifts') if (
                editable and (housing or plan.work_date >= today and not watch_publication)
            ) else '',
            'publish': reverse('deputy_mining_manager_publish') if can_publish else '',
            'off_equipment_transfer': reverse('deputy_off_equipment_transfer') if not housing and plan.work_date == today else '',
            'export': reverse('deputy_mining_manager_export', args=[plan.id]),
            'temporary_transfer_request': '' if housing else reverse('deputy_mining_manager_temporary_transfer_request'),
        },
        'summary': summary,
        'employees': [
            _employee_payload(
                employee,
                brigades=brigades, profiles=profiles,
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
        'factual_candidates': [
            {
                'id': employee.pk,
                'full_name': employee.full_name,
                'brigade_code': _employee_brigade_code(employee, profiles),
                'in_deputy_watch': _in_deputy_roster(employee, brigades, (), profiles),
                'position_label': employee.personnel_position.name if employee.personnel_position_id else employee.position,
                'specialization_issue': (
                    'Специализация отличается' if factual_specializations[employee.pk]
                    else 'Специализация не указана'
                ),
                'specialization_choices': choices_by_employee.get(employee.pk, []),
                'extension_until': extensions[employee.pk].extension_end.strftime('%d.%m.%Y') if employee.pk in extensions else '',
                'extension_expires_at': (
                    production_day_bounds(extensions[employee.pk].extension_end)[1].isoformat()
                    if employee.pk in extensions else ''
                ),
            }
            for employee in factual_candidates
        ],
        'secondary_employee_label': secondary_position_label,
        'temporary_transfer': {
            'available': bool(
                editable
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
DEPUTY_XLSX_TABLE_HEADER_ROW = 7


@never_cache
@gzip_page
@require_GET
def deputy_placement_people(request):
    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Требуется вход в расстановку.'}, status=403)
    housing_key = request.GET.get('housing', '')
    housing = get_housing_workspace(access, housing_key) if housing_key else None
    deputy = seat_holder(housing.incoming_watch_seat) if housing else access.employee
    brigades = seat_scope(housing.incoming_watch_seat) if housing else _deputy_brigades(deputy)
    people = placement_people_index(
        _work_date_from_request(request, allow_future=True),
        visible_candidate=lambda employee, extensions, profiles: _in_deputy_roster(employee, brigades, extensions, profiles),
        extension_lookup=lambda work_date, employee_ids: _deputy_extensions(
            deputy, work_date, employee_ids=employee_ids,
        ),
        housing=housing,
    )
    return JsonResponse({'access_id': access.pk, 'people': people})


def _excel_text(value):
    text = '' if value is None else str(value)
    if text.startswith(('=', '+', '-', '@')):
        return f"'{text}"
    return text


def _employee_excel_value(employee):
    if not employee:
        return 'Не назначен'
    details = []
    if employee.get('personnel_number'):
        details.append(f"Таб. № {employee['personnel_number']}")
    brigade_label = employee.get('brigade_label') or ''
    if brigade_label and brigade_label != 'Не указана':
        details.append(brigade_label)
    lines = [_excel_text(employee.get('full_name') or 'Сотрудник')]
    if details:
        lines.append(_excel_text(' · '.join(details)))
    return '\n'.join(lines)


def _crew_slot_excel_value(slot):
    primary = _employee_excel_value(slot.get('employee'))
    if slot.get('reported_name'):
        primary = _excel_text(slot['reported_name'])
        if (slot.get('specialization_review') or {}).get('warning', True):
            primary += '\nСпециализация отличается'
    secondary = slot.get('secondary_employee')
    if not secondary:
        return primary
    secondary_label = slot.get('secondary_label') or 'Дополнительный участник'
    return f'{primary}\n{_excel_text(secondary_label)}:\n{_employee_excel_value(secondary)}'


def _style_merged_range(sheet, cell_range, *, fill, font, alignment, border):
    anchor_reference = cell_range.split(':', 1)[0]
    if ':' in cell_range and cell_range.split(':', 1)[1] != anchor_reference:
        sheet.merge_cells(cell_range)
    selected_cells = sheet[cell_range]
    if not isinstance(selected_cells, tuple):
        selected_cells = ((selected_cells,),)
    elif selected_cells and not isinstance(selected_cells[0], tuple):
        selected_cells = (selected_cells,)
    for row in selected_cells:
        for cell in row:
            cell.fill = fill
            cell.border = border
            cell.alignment = alignment
    anchor = sheet[anchor_reference]
    anchor.font = font
    return anchor


def _crew_export_plans(plan):
    """One source per category, ordered like the board. Never open a draft on download."""
    roles = Role.objects.filter(is_active=True, code__in=CATEGORY_LABELS).in_bulk(field_name='code')
    roles[plan.role.code] = plan.role
    plans = CrewPlan.objects.filter(
        work_date=plan.work_date, housing_preparation_id=plan.housing_preparation_id,
        role__code__in=CATEGORY_LABELS,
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
    # Fill unopened tabs from active assignments only, never from unapproved edits.
    include_live = plan.status == CrewPlanStatus.PUBLISHED and plan.work_date == production_work_date()
    for code in CATEGORY_LABELS:
        if code in selected:
            yield selected[code]
        elif code in roles and (include_live or plan.status in (CrewPlanStatus.DRAFT, CrewPlanStatus.PREPARATION)):
            yield CrewPlan(
                work_date=plan.work_date, role=roles[code], housing_preparation=plan.housing_preparation,
                status=CrewPlanStatus.PREPARATION if plan.housing_preparation_id else CrewPlanStatus.DRAFT,
            )


def build_deputy_crew_plan_workbook(plan, *, actor):
    rows = []
    summary = Counter()
    includes_live = False
    for source in _crew_export_plans(plan):
        payload = build_crew_plan_payload(source, for_export=True)
        if plan.status == CrewPlanStatus.PUBLISHED and not source.pk and payload['rows']:
            includes_live = True
        summary.update(payload['summary'])
        rows.extend((CATEGORY_LABELS[source.role.code], row) for row in payload['rows'])
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Расстановка'
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 90

    colors = {
        'ink': '162022',
        'muted': '647277',
        'line': 'CDD7DA',
        'line_soft': 'DDE5E7',
        'panel': 'F7FAF9',
        'panel_soft': 'E9F0EE',
        'green': '198E55',
        'green_soft': 'DFF5EA',
        'yellow_soft': 'FFF0C9',
        'red': 'D64A42',
        'red_soft': 'FFE2DF',
        'white': 'FFFFFF',
    }
    thin = Side(style='thin', color=colors['line'])
    table_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    metadata_border = Border(bottom=Side(style='thin', color=colors['line_soft']))
    title_fill = PatternFill('solid', fgColor=colors['ink'])
    green_fill = PatternFill('solid', fgColor=colors['green'])
    green_soft_fill = PatternFill('solid', fgColor=colors['green_soft'])
    panel_fill = PatternFill('solid', fgColor=colors['panel'])
    panel_soft_fill = PatternFill('solid', fgColor=colors['panel_soft'])
    yellow_fill = PatternFill('solid', fgColor=colors['yellow_soft'])
    red_fill = PatternFill('solid', fgColor=colors['red_soft'])

    title = _style_merged_range(
        sheet,
        'A1:F1',
        fill=title_fill,
        font=Font(name='Arial', size=18, bold=True, color=colors['white']),
        alignment=Alignment(horizontal='left', vertical='center'),
        border=Border(),
    )
    title.value = 'COPPER RESOURCES · РАССТАНОВКА ПО ТЕХНИКЕ'
    sheet.row_dimensions[1].height = 32

    subtitle = _style_merged_range(
        sheet,
        'A2:F2',
        fill=PatternFill('solid', fgColor=colors['ink']),
        font=Font(name='Arial', size=11, bold=True, color='DFF5EA'),
        alignment=Alignment(horizontal='left', vertical='center'),
        border=Border(bottom=Side(style='medium', color=colors['green'])),
    )
    scope = plan.housing_preparation.incoming_watch_name if plan.housing_preparation_id else 'Вся техника'
    subtitle.value = _excel_text(f'{scope} · дата расстановки {plan.work_date:%d.%m.%Y}')
    sheet.row_dimensions[2].height = 22

    status_fill, status_color = {
        CrewPlanStatus.DRAFT: (yellow_fill, '8A5B00'),
        CrewPlanStatus.PUBLISHED: (green_soft_fill, colors['green']),
        CrewPlanStatus.SUPERSEDED: (panel_soft_fill, colors['muted']),
    }.get(plan.status, (panel_soft_fill, colors['muted']))
    metadata_alignment = Alignment(horizontal='left', vertical='center')
    metadata_font = Font(name='Arial', size=10, bold=True, color=colors['ink'])
    status = plan.get_status_display()
    if includes_live:
        status += ' + действующие назначения'
    metadata_ranges = (
        ('A3:B3', panel_fill, metadata_font, 'Все виды техники'),
        ('C3:D3', status_fill, Font(name='Arial', size=10, bold=True, color=status_color), f"Статус: {status}"),
        ('E3:F3', panel_fill, metadata_font, f"Видов техники: {len({label for label, _ in rows})}"),
        (
            'A4:F4',
            panel_fill,
            metadata_font,
            f"Сформировал: {actor.full_name or 'Пользователь'}   ·   "
            f"Сформировано: {timezone.localtime():%d.%m.%Y %H:%M}",
        ),
    )
    for cell_range, fill, font, value in metadata_ranges:
        anchor = _style_merged_range(
            sheet,
            cell_range,
            fill=fill,
            font=font,
            alignment=metadata_alignment,
            border=metadata_border,
        )
        anchor.value = _excel_text(value)
    sheet.row_dimensions[3].height = 23
    sheet.row_dimensions[4].height = 23

    summary_cell = _style_merged_range(
        sheet,
        'A5:F5',
        fill=green_soft_fill,
        font=Font(name='Arial', size=10, bold=True, color=colors['green']),
        alignment=Alignment(horizontal='left', vertical='center'),
        border=Border(
            top=Side(style='thin', color=colors['green']),
            bottom=Side(style='thin', color=colors['green']),
        ),
    )
    summary_cell.value = (
        f"Техника: {summary['equipment_total']}    "
        f"Основных мест занято: {summary['assigned_count']}    "
        f"Дополнительных: {summary['secondary_assigned_count']}    "
        f"Не заполнено: {summary['unfilled_count']}    "
        f"Конфликты: {summary['conflict_count']}    "
        f"Изменено: {summary['changed_count']}"
    )
    sheet.row_dimensions[5].height = 24
    sheet.row_dimensions[6].height = 8

    headers = ('Техника', 'Вид техники', 'Первая смена', 'Вторая смена', 'Модель', 'Примечание')
    for column, header in enumerate(headers, start=1):
        cell = sheet.cell(DEPUTY_XLSX_TABLE_HEADER_ROW, column, header)
        cell.fill = green_fill
        cell.font = Font(name='Arial', size=10, bold=True, color=colors['white'])
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        cell.border = table_border
    sheet.row_dimensions[DEPUTY_XLSX_TABLE_HEADER_ROW].height = 28

    data_start_row = DEPUTY_XLSX_TABLE_HEADER_ROW + 1
    widths = {'A': 14, 'B': 23, 'C': 35, 'D': 35, 'E': 21, 'F': 24}
    previous_category = None
    section_border = Border(left=thin, right=thin, top=Side(style='medium', color=colors['green']), bottom=thin)
    for row_index, (category, row) in enumerate(rows, start=data_start_row):
        equipment = row['equipment']
        slots = {slot['shift_type']: slot for slot in row['slots']}
        day_slot = slots.get(WorkShiftType.SHIFT_1, {})
        night_slot = slots.get(WorkShiftType.SHIFT_2, {})
        issues = []
        if not equipment.get('is_active'):
            issues.append('Техника недоступна')
        for slot in (day_slot, night_slot):
            if slot.get('issue'):
                issues.append(f"{slot.get('label') or 'Смена'}: {slot['issue']}")
        values = (
            _excel_text(equipment.get('label')),
            category,
            _crew_slot_excel_value(day_slot),
            _crew_slot_excel_value(night_slot),
            _excel_text(equipment.get('model_label') or equipment.get('type_label')),
            _excel_text('\n'.join(issues)),
        )
        base_fill = panel_fill if (row_index - data_start_row) % 2 == 0 else PatternFill('solid', fgColor='FFFFFF')
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row_index, column, value)
            cell.fill = base_fill
            cell.font = Font(name='Arial', size=9, color=colors['ink'], bold=column == 1)
            cell.alignment = Alignment(
                horizontal='left',
                vertical='center',
                wrap_text=True,
            )
            cell.border = section_border if category != previous_category else table_border
        if category != previous_category:
            sheet.cell(row_index, 2).fill = green_soft_fill
            sheet.cell(row_index, 2).font = metadata_font
        previous_category = category
        for column, slot in ((3, day_slot), (4, night_slot)):
            cell = sheet.cell(row_index, column)
            if slot.get('conflict'):
                cell.fill = red_fill
                cell.font = Font(name='Arial', size=9, bold=True, color=colors['red'])
            elif not slot.get('employee') and not slot.get('reported_name'):
                cell.fill = yellow_fill
                cell.font = Font(name='Arial', size=9, italic=True, color='8A5B00')
        if issues:
            sheet.cell(row_index, 6).fill = red_fill
            sheet.cell(row_index, 6).font = Font(name='Arial', size=9, bold=True, color=colors['red'])
        # A second seat and long names can span more than five lines on paper.
        lines = max(
            sum(max(1, (len(line) + width - 3) // (width - 2)) for line in value.split('\n'))
            for value, width in zip(values, widths.values())
        )
        sheet.row_dimensions[row_index].height = min(409, max(34, 5 + 13 * lines))

    last_row = max(DEPUTY_XLSX_TABLE_HEADER_ROW, sheet.max_row)
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width

    sheet.freeze_panes = f'C{data_start_row}'
    sheet.auto_filter.ref = f'A{DEPUTY_XLSX_TABLE_HEADER_ROW}:F{last_row}'
    sheet.print_area = f'A1:F{last_row}'
    sheet.print_title_rows = f'{DEPUTY_XLSX_TABLE_HEADER_ROW}:{DEPUTY_XLSX_TABLE_HEADER_ROW}'
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = sheet.ORIENTATION_LANDSCAPE
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.print_options.horizontalCentered = True
    sheet.page_margins = PageMargins(left=.25, right=.25, top=.35, bottom=.45, header=.15, footer=.2)
    sheet.oddFooter.center.text = 'Страница &P из &N'
    sheet.oddFooter.center.size = 9
    sheet.oddFooter.center.color = colors['muted']
    sheet.oddFooter.right.text = 'Коппер Ресорсез'
    sheet.oddFooter.right.size = 9
    sheet.oddFooter.right.color = colors['muted']
    return workbook


def _deputy_crew_plan_filename(plan):
    status = {
        CrewPlanStatus.DRAFT: 'черновик',
        CrewPlanStatus.PREPARATION: 'подготовка',
        CrewPlanStatus.PUBLISHED: 'опубликовано',
        CrewPlanStatus.SUPERSEDED: 'архив',
    }.get(plan.status, plan.status)
    localized = f'Расстановка_вся_техника_{plan.work_date:%Y-%m-%d}_{status}.xlsx'
    ascii_name = f'crew_plan_all_{plan.work_date:%Y-%m-%d}_{plan.status}.xlsx'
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
    housing = get_housing_workspace(access, housing_key) if housing_key and not requested_plan_id else None
    if request.GET.get('watch_shift_changes') == '1':
        rows = [] if housing else watch_shift_changes_for_display(selected_date, brigades=watch_scope)
        conflicts = placement_shift_conflicts(today, rows) if selected_date == today and not requested_plan_id else []
        from settlement.crew_conflicts import housing_conflicts
        issues = housing_conflicts(housing, selected_date, access.employee, brigades) if (
            not requested_plan_id and (housing or selected_date == today)
        ) else []
        return JsonResponse({'rows': rows, 'conflicts': conflicts, 'housing_conflicts': issues})
    role = _role_from_request(request)
    if housing:
        selected_date = housing.arrival_from
        plan = open_housing_crew(housing, role=role, actor=access.employee)
    elif requested_plan_id:
        plan = get_object_or_404(
            CrewPlan.objects.filter(
                role=role,
                status__in=[CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED],
            ),
            id=requested_plan_id,
        )
        selected_date = plan.work_date
    elif selected_date == today:
        plan, _ = get_or_create_crew_draft(work_date=selected_date, role=role, actor=access.employee)
    elif selected_date > today:
        plan = CrewPlan.objects.filter(work_date=selected_date, role=role, status=CrewPlanStatus.DRAFT).first()
    else:
        plan = (
            CrewPlan.objects
            .filter(work_date=selected_date, role=role, status=CrewPlanStatus.PUBLISHED)
            .order_by('-revision')
            .first()
        )
        transferred = CrewPlan.objects.filter(work_date=selected_date, role=role, status=CrewPlanStatus.DRAFT).first()
        if transferred and transferred_project(transferred):
            plan = transferred
    payload = build_crew_plan_payload(plan, deputy=access.employee)
    if not plan:
        payload['categories'] = _crew_category_navigation(selected_date)
        payload['role'] = {'code': role.code, 'label': role.name}
    if data_only:
        return JsonResponse({'payload': payload, 'access_id': access.pk,
                             'current_date': production_work_date().isoformat()})
    active_housing, next_housing = housing_workspaces()
    current_deputy_name = next_housing.watch_leader_name(incoming=False, short=True) if next_housing else (
        active_housing.incoming_watch_short_name if active_housing else ''
    )
    source_board = housing or next_housing or active_housing
    other_board = active_housing if source_board == next_housing else next_housing
    source_url = housing_crew_url(role.code, board=source_board) if (
        source_board and can_open_housing_crew(access, source_board)
    ) else ''
    other_url = housing_crew_url(role.code, board=other_board) if (
        other_board and can_open_housing_crew(access, other_board)
    ) else ''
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
            'source_board': source_board, 'source_placement_url': source_url,
            'other_board': other_board, 'other_placement_url': other_url,
            'current_placement_url': housing_crew_url(role.code),
            'placement_snapshot': bool(requested_plan_id),
            'watch_shift_changes': [] if housing else watch_shift_changes_for_display(selected_date, brigades=watch_scope),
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
    workbook = build_deputy_crew_plan_workbook(plan, actor=access.employee)
    ascii_name, localized_name = _deputy_crew_plan_filename(plan)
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
                deputy = seat_holder(board.incoming_watch_seat)
                _, members = housing_roster(board)
                scope = seat_scope(board.incoming_watch_seat)
                if scope != ALL_BRIGADES:
                    profiles = watch_profiles_on_date(board.arrival_from, members)
                    extensions = _deputy_extensions(deputy, board.arrival_from, employee_ids=members)
                    members = {pk for pk in members if pk in extensions or belongs_to_deputy_watch(profiles.get(pk), scope)}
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
    declined = previous and not previous['coming']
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
    from settlement.watch_arrival_scope import deputy_can_access_draft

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
        if watch and not deputy_can_access_draft(watch, brigades):
            raise ValidationError('Нет доступа к проекту этой бригады.')

        def validate_new_employee(candidate, work_date, deputy=access.employee):
            scope = _deputy_brigades(deputy)
            if scope == ALL_BRIGADES:
                return
            profiles = watch_profiles_on_date(work_date, [candidate.pk])
            if _in_deputy_roster(candidate, scope, (), profiles):
                return
            extensions = _deputy_extensions(deputy, work_date, employee_ids=[candidate.pk])
            if not _in_deputy_roster(candidate, scope, extensions, profiles):
                raise ValidationError('У сотрудника другой бригады нет согласованного продления на эту дату.')

        def update_slot(board=None):
            def validate_housing_employee(candidate, _work_date):
                check_housing_member(candidate, board)
                validate_new_employee(candidate, _work_date, seat_holder(board.incoming_watch_seat))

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
                validate_new_employee=validate,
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
        if request.method == 'GET':
            board = get_housing_workspace(access, str(board_id))
            preview = housing_watch_preview(board, production_work_date())
        else:
            body = _json_payload(request)
            if not isinstance(body, dict):
                raise ValidationError('Откройте перенос ещё раз.')
            preview = transfer_housing_watch(board_id, access=access, snapshot=body.get('snapshot'))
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


def deputy_mining_manager_reports_view(request):
    access = deputy_access_from_request(request, watch_required=False)
    if not access:
        return redirect('role_home')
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
    return render(
        request,
        'reports/deputy_mining_manager_reports.html',
        {'access': access, 'publications': publications},
    )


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

"""Общий пульт только для чтения по PIN организации и для просмотра из админки."""

from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from itertools import count

from django.db.models import F, Q
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from assignments.models import AssignmentStatus, ExcavatorPlacement, HaulAssignment, HaulAssignmentAction
from core.production_time import business_localtime, production_shift_bounds, production_shift_context, production_shift_label
from downtimes.models import DowntimeEvent
from references.models import Equipment
from shifts.models import EmployeeShift
from shifts.services import calculate_progress_from_snapshot_facts
from users.contractor_board_access import BOARD_PIN_PATTERN, BOARD_SESSION_KEY, board_session, sign_in_by_board_pin
from users.excavator_machine_access import SHIFT_PIN_LENGTH, eligible_machine_queryset, is_machine_actor, shift_actor_key
from users.live_monitor import application_presence_by_employee_ids
from users.models import Employee
from users.role_apps import (
    CONTRACTOR_DISPATCHER, get_role_app, role_app_manifest_response, role_app_service_worker_response,
)

from . import views as dispatcher
from .dispatcher_dashboard_projection import (
    dispatcher_complex_fields, dispatcher_complex_label, dispatcher_complex_state_code, dispatcher_complex_zones,
    dispatcher_downtime_reason_label, dispatcher_equipment_presence_fields, dispatcher_equipment_sort_key,
    dispatcher_tile_plan_fields, dispatcher_truck_rack_fields, dispatcher_truck_state_code,
)
from .dispatcher_excavator_report import excavator_report_from_trips, truck_report_from_trips
from .models import OPEN_TRIP_STATUSES, Trip, TripStatus


@never_cache
@require_http_methods(['GET', 'POST'])
def login(request):
    if getattr(request, 'observer_mode', False):
        return HttpResponse(status=403)
    error = ''
    status = 200
    if request.method == 'POST':
        result = sign_in_by_board_pin(request, request.POST.get('pin', '').strip())
        if result == 'ok':
            return redirect('dispatcher_control')
        if result == 'retry':
            status = 429
            error = 'Слишком много попыток. Попробуйте снова через несколько минут.'
        else:
            status = 400
            error = 'PIN не подошёл или доступ отключён.'
    elif BOARD_SESSION_KEY in request.session:
        if board_session(request):
            return redirect('dispatcher_control')
        request.session.flush()
        error = 'Доступ к пульту изменился. Уточните PIN у администратора.'
    return render(request, 'users/excavator_machine_login.html', {
        'board_pin_login': True, 'combined_mobile_login': True, 'login_step': 'pin',
        'login_role_app': get_role_app(CONTRACTOR_DISPATCHER),
        'pin_length': SHIFT_PIN_LENGTH, 'pin_max_length': SHIFT_PIN_LENGTH,
        'pin_placeholder': '•' * SHIFT_PIN_LENGTH, 'pin_pattern': BOARD_PIN_PATTERN.pattern,
        'error': error,
    }, status=status)


@require_safe
def manifest(request):
    return role_app_manifest_response(request, CONTRACTOR_DISPATCHER)


@require_safe
def worker(request):
    return role_app_service_worker_response(request, CONTRACTOR_DISPATCHER)


@never_cache
@require_safe
def control(request):
    if request.session.get('employee_access_id') or getattr(request, 'observer_mode', False):
        return HttpResponse('Нет доступа к пульту подрядчика.', status=403)
    current = board_session(request)
    if not current:
        if request.headers.get('X-Contractor-Board') == 'refresh':
            return HttpResponse(status=403 if BOARD_SESSION_KEY in request.session else 401)
        return redirect('contractor_dispatcher_login')
    organization, revision = current
    return render_board(request, organization, revision)


def render_board(request, organization, revision, *, preview_return_url=''):
    """Обе точки входа проверяют доступ до построения одинаковой выборки."""
    context = board_context(organization, timezone.now())
    context['revision'] = revision
    if preview_return_url:
        context['contractor_preview_return_url'] = preview_return_url
        context['dispatcher_page_title'] = f'Просмотр · {organization} · Пульт подрядчика'
    refresh = request.headers.get('X-Contractor-Board') == 'refresh'
    context['dispatcher_scoped_refresh'] = refresh
    template = 'trips/includes/dispatcher_board.html' if refresh else 'trips/dispatcher_control.html'
    response = render(request, template, context)
    response['X-Contractor-Board'] = 'v1'
    # Старые версии service worker вызывали Cache.put и для no-store.
    response['Vary'] = '*'
    response['Referrer-Policy'] = 'no-referrer'
    return response


def _belongs_to_fleet(shift, equipment):
    # Сменный PIN привязан одновременно к машине, организации и номеру смены.
    # Одной сегодняшней записи в справочнике недостаточно после передачи техники.
    if is_machine_actor(shift.employee):
        return shift.employee.personnel_number == shift_actor_key(equipment, shift.shift_type)
    opened_on = business_localtime(shift.opened_at).date()
    return (
        shift.employee.employment_type == Employee.EmploymentType.CONTRACTOR
        and shift.employee.contractor_organization_id == equipment.contractor_organization_id
        and shift.employee.contractor_access_from <= opened_on <= shift.employee.contractor_access_until
    )


def _facts(loads):
    return {
        'trip_count': len(loads),
        'volume_m3': sum((trip.volume_m3 or Decimal(0) for trip in loads), Decimal(0)),
        'tonnage': sum((trip.tonnage or Decimal(0) for trip in loads), Decimal(0)),
    }


def _numbers(facts):
    return {
        'count': facts['trip_count'],
        'volume': dispatcher.format_dispatcher_plan_number(facts['volume_m3']),
        'tons': dispatcher.format_dispatcher_plan_number(facts['tonnage']),
    }


def _duration(value):
    return 'менее минуты' if timedelta(0) < value < timedelta(minutes=1) else dispatcher.dispatcher_duration_label(value)


def _time(value):
    return business_localtime(value).strftime('%H:%M') if value else ''


def _hourly_loads(trips, start, now):
    counts = Counter(business_localtime(t.loaded_at or t.created_at).hour for t in trips)
    peak = max(counts.values(), default=1)
    hours = []
    while start <= now:
        count = counts[start.hour]
        hours.append({'label': start.strftime('%H'), 'count': count, 'height': round(100 * count / peak)})
        start += timedelta(hours=1)
    return hours


def _fleet_shifts(fleet, start, now, workplace):
    shifts = {}
    for shift in EmployeeShift.objects.filter(
        equipment_id__in=fleet, workplace_code__in=('', workplace), opened_at__lte=now,
    ).filter(Q(closed_at__isnull=True) | Q(closed_at__gte=start)).select_related(
        'employee', 'equipment', 'plan_group',
    ).order_by('-opened_at', '-pk'):
        if _belongs_to_fleet(shift, fleet[shift.equipment_id]):
            shifts[shift.pk] = shift

    current = {}
    latest = {}
    presence = application_presence_by_employee_ids(
        [s.employee_id for s in shifts.values() if not s.closed_at], now=now,
    )
    for shift in shifts.values():
        shift.application_presence = presence.get(shift.employee_id, {})
        if not shift.closed_at:
            if not dispatcher.mining_master_equipment_shift_is_current(shift, now=now):
                continue
            current[shift.equipment_id] = shift
        latest.setdefault(shift.equipment_id, shift)

    return shifts, current, latest


def _shift_data(fleet, start, now):
    shifts, current, latest = _fleet_shifts(fleet, start, now, 'excavator_operator')
    # Как в пульте диспетчера: время фактической погрузки, для старых записей
    # время создания. План привязан к своей смене машиниста, в том числе ранней.
    loads = defaultdict(list)
    plan_loads = defaultdict(list)
    trips = Trip.objects.filter(
        excavator_id__in=fleet, loading_shift_id__in=shifts, loading_shift__equipment_id=F('excavator_id'),
    ).filter(
        Q(excavator_operator_id__isnull=True) | Q(excavator_operator_id=F('loading_shift__employee_id')),
    ).exclude(status=TripStatus.CANCELLED).select_related(
        'rock_type', 'truck', 'actual_dump_point', 'assigned_dump_point', 'dump_point', 'driver_control_shift',
    )
    for trip in trips:
        at = trip.loaded_at or trip.created_at
        if at > now or at < shifts[trip.loading_shift_id].opened_at:
            continue
        if at >= start:
            loads[trip.excavator_id].append(trip)
        if trip.loading_shift_id == getattr(latest.get(trip.excavator_id), 'pk', None):
            plan_loads[trip.excavator_id].append(trip)

    events, report_events = _fleet_downtimes(shifts.values(), start, now)
    return current, latest, loads, plan_loads, events, report_events


def _fleet_downtimes(shifts, start, now):
    events = defaultdict(list)
    report_events = defaultdict(list)
    windows = defaultdict(list)
    for shift in shifts:
        windows[shift.equipment_id].append(shift)
    for event in DowntimeEvent.objects.filter(
        equipment_id__in=windows, started_at__lte=now,
    ).filter(Q(ended_at__isnull=True) | Q(ended_at__gt=start)).select_related(
        'reason', 'reason__equipment_state',
    ).order_by('-started_at', '-pk'):
        subject = event.subject_employee_id or event.employee_id
        owner = next((s for s in windows[event.equipment_id] if (
            s.opened_at <= event.started_at and (not s.closed_at or event.started_at < s.closed_at)
            and (not subject or subject == s.employee_id)
        )), None)
        if not owner:
            continue
        end = min(event.ended_at or now, owner.closed_at or now, now)
        elapsed = max(timedelta(0), end - max(start, event.started_at))
        # Ограничиваем интервал сменой владельца только в памяти, без закрытия простоя в БД.
        if owner.closed_at and (event.ended_at is None or owner.closed_at < event.ended_at):
            event.ended_at = owner.closed_at
        report_events[event.equipment_id].append(event)
        events[event.equipment_id].append({
            'reason': dispatcher_downtime_reason_label(event),
            'color': dispatcher.downtime_reason_color_group(event.reason),
            'start': _time(max(start, event.started_at)),
            'end': _time(end) if event.ended_at or owner.closed_at else '',
            'duration': _duration(elapsed), 'elapsed': elapsed,
        })
    return events, report_events


def _scope_excavator_report(report, own_truck_ids):
    """Сохраняем группировку рейсов на своём экскаваторе без номеров и ID сторонних машин."""
    masked = {}
    for truck in report['trucks']:
        if truck['id'] not in own_truck_ids:
            index = len(masked) + 1
            key = truck['id']
            masked[key] = (f'external-{index}', f'Сторонний {index}')
            truck['id'], truck['truck_label'] = masked[key]
            del truck['truck']
    # Внутренние направления стороннего транспорта не выдаём в справочном виде.
    # Одна точка получает одну подпись во всех строках, фильтрах и итогах.
    own_points = {
        name for t in report['trips'] if t['truck_id'] in own_truck_ids
        for name in (t['destination'], t['assigned']) if name
    }
    aliases = {}
    # Реальная точка своего самосвала также может называться «Точка 1».
    point_labels = (f'Точка {i}' for i in count(1) if f'Точка {i}' not in own_points)

    def destination(name):
        if not name or name in own_points:
            return name
        if name not in aliases:
            aliases[name] = next(point_labels)
        return aliases[name]

    for point in report['destinations']:
        point['label'] = destination(point['label'])
    for trip in report['trips']:
        if trip['truck_id'] in masked:
            trip['truck_id'], trip['truck_label'] = masked[trip['truck_id']]
            del trip['truck']
        trip['destination'] = destination(trip['destination'])
        trip['assigned'] = destination(trip['assigned'])
    return report


def board_context(organization, now):
    period = production_shift_context(now)
    start, end = production_shift_bounds(period.production_date, period.shift_type)
    fleet = {item.pk: item for item in eligible_machine_queryset().filter(
        contractor_organization=organization,
    ).select_related('model', 'excavator_placement__work_rock_type', 'excavator_placement__loading_point_ref')}
    current, latest, loads, plan_loads, events, report_events = _shift_data(fleet, start, now)
    own_trucks = _organization_trucks(organization)
    own_truck_ids = {truck.pk for truck in own_trucks}
    moving_ids = {t.truck_id for trips in loads.values() for t in trips if t.status in OPEN_TRIP_STATUSES}
    open_truck_shifts = set(EmployeeShift.objects.filter(
        equipment_id__in=moving_ids, closed_at__isnull=True,
    ).values_list('equipment_id', flat=True))
    pending = set(HaulAssignment.objects.filter(
        excavator_id__in=current, status=AssignmentStatus.PENDING, ended_at__isnull=True,
    ).exclude(action=HaulAssignmentAction.RELEASE).values_list('excavator_id', flat=True))
    states = dispatcher.get_equipment_state_ui_map()
    cards = []
    for item in sorted(fleet.values(), key=dispatcher_equipment_sort_key):
        key = item.pk
        shift = current.get(key)
        last = latest.get(key)
        placement = getattr(item, 'excavator_placement', None) if shift else None
        presence = shift.application_presence if shift else {}
        assigned, ready = dispatcher.excavator_assigned_truck_counts(item)[:2] if shift else (0, 0)
        active = next((e for e in events[key] if not e['end']), None) if shift else None
        code = dispatcher_complex_state_code(
            is_active=item.is_active, has_pending=key in pending,
            has_active_trips=any(t.status in OPEN_TRIP_STATUSES for t in plan_loads[key]),
            has_accepted=bool(assigned),
            is_in_active_zone=bool(placement and placement.zone == ExcavatorPlacement.Zone.ACTIVE),
        ) if shift else 'off_shift'
        state = dispatcher.equipment_state_ui(states, code)
        color = active['color'] if active else state['color_group']
        progress = calculate_progress_from_snapshot_facts(last, _facts(plan_loads[key])) if last else None
        trips = sorted(loads[key], key=lambda t: (t.loaded_at or t.created_at, t.pk), reverse=True)
        plan = dispatcher.plan_progress_display_context(progress)
        report = excavator_report_from_trips(
            item, trips, plan=plan, start=start, end=end, now=now, open_shifts=open_truck_shifts,
            format_number=dispatcher.format_dispatcher_plan_number, downtime_events=report_events[key],
        )
        cards.append({
            'id': key, 'name': dispatcher_complex_label(item), 'number': item.garage_number,
            'model': item.model.name if item.model_id else '', 'color': color,
            'presence_fields': dispatcher_equipment_presence_fields(key, current),
            'equipment_state_code': code,
            'status': active['reason'] if active else state['label'],
            'presence': presence.get('status_label'), 'seen': _time(presence.get('last_seen_at')),
            'open': bool(shift), 'opened': _time(last.opened_at) if last else '',
            'closed': _time(last.closed_at) if last else '',
            'fuel': last.start_fuel if last else None, 'engine': last.start_engine_hours if last else None,
            'end_fuel': last.end_fuel if last else None, 'end_engine': last.end_engine_hours if last else None,
            'point': placement.loading_point if placement else '',
            'horizon': placement.effective_loading_horizon if placement else '',
            'block': placement.effective_loading_block if placement else '',
            'rock': str(placement.work_rock_type) if placement and placement.work_rock_type_id else '',
            'assigned': assigned, 'ready': ready,
            'assignment_summary': f'Назначено {assigned} · к погрузке {ready}' if shift else '',
            'plan': plan, 'excavator_shift': _scope_excavator_report(report, own_truck_ids),
            'active': active, 'events': events[key], 'hours': _hourly_loads(trips, start, now),
            'idle': _duration(sum((e['elapsed'] for e in events[key]), timedelta())),
            'last_load': _time(trips[0].loaded_at or trips[0].created_at) if trips else '',
            **_numbers(_facts(trips)),
        })
    all_loads = [trip for group in loads.values() for trip in group]
    context = {
        'organization': str(organization), 'cards': cards,
        'working_count': len(current),
        'totals': _numbers(_facts(all_loads)),
        'idle': _duration(sum((e['elapsed'] for group in events.values() for e in group), timedelta())),
        'updated': business_localtime(now).strftime('%H:%M:%S'),
        'date': period.production_date.strftime('%d.%m.%Y'),
        'shift': production_shift_label(period.shift_type), 'start': _time(start), 'end': _time(end),
    }
    truck_details, truck_tiles = _truck_details(own_trucks, fleet, loads, start, now)
    context.update(_dispatcher_board(own_trucks, context, now, states, truck_details, truck_tiles))
    return context


def _rows(*pairs):
    return [{'label': label, 'value': str(value)} for label, value in pairs if value not in (None, '')]


def _metrics(numbers, idle):
    return _rows(('Рейсы', numbers['count']), ('Объём, м³', numbers['volume']),
                 ('Масса, т', numbers['tons']), ('Простой', idle))


def _excavator_detail(card):
    def indicator(value, unit):
        return f'{value} {unit}' if value is not None else ''

    return {
        'category': 'complex' if card['open'] else 'equipment',
        'type': 'Комплекс' if card['open'] else 'Экскаватор',
        'label': card['name'] if card['open'] else card['number'],
        'status_label': card['status'], 'status_key': card['color'], 'number': card['number'],
        'zone': card['point'] or ' · '.join(filter(None, (card['current_horizon'], card['current_block']))),
        'plan': dispatcher.dispatcher_plan_api_payload(card['plan']),
        'details': _rows(
            ('Гаражный номер', card['number']), ('Модель', card['model']),
            ('Связь', card['presence']), ('Последний сигнал', card['seen']),
            ('Открытие смены', card['opened']), ('Закрытие смены', card['closed']),
            ('Порода', card['rock']), ('Последняя погрузка', card['last_load']),
            ('Самосвалы', card['assignment_summary']),
            ('Топливо в начале', indicator(card['fuel'], 'л')), ('Топливо в конце', indicator(card['end_fuel'], 'л')),
            ('Моточасы в начале', card['engine']), ('Моточасы в конце', card['end_engine']),
        ),
        'shift_report': {'excavator_shift': card['excavator_shift']},
    }


def _organization_trucks(organization):
    # Не используем общий гараж даже как источник для клиентской фильтрации.
    return Equipment.objects.filter(
        contractor_organization=organization, contractor_organization__is_active=True,
        is_own=False, is_active=True, archived_at__isnull=True,
        equipment_type__name='Самосвал', equipment_type__is_active=True,
    ).select_related('model')


def _truck_details(trucks, excavators, loads, start, now):
    """Только смены своей организации. Не обращаемся к общей карточке или списку персонала."""
    fleet = {truck.pk: truck for truck in trucks}
    _, current, latest = _fleet_shifts(fleet, start, now, 'driver')
    by_truck = defaultdict(list)
    # Без входа водителя доступны только погрузки, уже видимые на своём экскаваторе.
    for group in loads.values():
        for trip in group:
            if (trip.truck_id in fleet and trip.truck_id not in latest and not trip.driver_id
                    and not trip.unloading_shift_id and not trip.driver_control_shift_id):
                by_truck[trip.truck_id].append(trip)
    trips = Trip.objects.filter(truck_id__in=latest).filter(
        Q(unloading_shift_id__in=[s.pk for s in latest.values()]) | Q(status__in=OPEN_TRIP_STATUSES)
    ).exclude(status=TripStatus.CANCELLED).select_related(
        'excavator', 'rock_type', 'dump_point', 'actual_dump_point', 'assigned_dump_point', 'driver_control_shift',
    )
    for trip in trips:
        shift = latest[trip.truck_id]
        if (trip.driver_id not in (None, shift.employee_id)
                or trip.driver_control_shift_id not in (None, shift.pk)
                or trip.unloading_shift_id not in (None, shift.pk)):
            continue
        if trip.status in OPEN_TRIP_STATUSES:
            if shift.closed_at or (trip.driver_participation_recorded and not trip.driver_control_shift_id):
                continue
        elif trip.unloading_shift_id != shift.pk:
            continue
        at = trip.loaded_at or trip.created_at
        until = min(shift.closed_at or now, now)
        if shift.opened_at <= at <= (trip.completed_at or at) <= until:
            by_truck[trip.truck_id].append(trip)

    since = min((s.opened_at for s in latest.values()), default=start)
    events, report_events = _fleet_downtimes(latest.values(), since, now)
    details = {}
    tiles = {}
    for key, truck in fleet.items():
        shift = latest.get(key)
        presence = current[key].application_presence if key in current else {}
        rows = sorted(by_truck[key], key=lambda t: (t.completed_at or t.loaded_at or t.created_at, t.pk), reverse=True)
        completed = [t for t in rows if t.status == TripStatus.COMPLETED]
        progress = calculate_progress_from_snapshot_facts(shift, _facts(completed)) if shift else None
        plan = dispatcher.plan_progress_display_context(progress)
        report = truck_report_from_trips(
            truck, rows, plan=plan, start=shift.opened_at if shift else start,
            end=min(shift.closed_at or now, now) if shift else now, now=now,
            has_driver_shift=bool(shift), format_number=dispatcher.format_dispatcher_plan_number,
            downtime_events=report_events[key], own_excavator_ids=excavators,
        )
        active = next((e for e in events[key] if not e['end']), None) if key in current else None
        tiles[str(key)] = {
            **dispatcher_tile_plan_fields(plan), **dispatcher_equipment_presence_fields(key, current),
        }
        details[str(key)] = {
            'type': 'Самосвал', 'label': truck.garage_number, 'number': truck.garage_number, 'category': 'equipment',
            'details': _rows(
                ('Гаражный номер', truck.garage_number), ('Модель', truck.model.name if truck.model else ''),
                ('Связь', presence.get('status_label')), ('Последний сигнал', _time(presence.get('last_seen_at'))),
                ('Открытие смены', _time(shift.opened_at) if shift else ''),
                ('Закрытие смены', _time(shift.closed_at) if shift else ''),
                ('Последняя разгрузка', _time(completed[0].completed_at) if completed else ''),
            ),
            'plan': dispatcher.dispatcher_plan_api_payload(plan),
            'shift_report': {'truck_shift': report},
            'downtime': _active_downtime(active, now),
        }
    return details, tiles


def _active_downtime(active, now):
    return {
        'active': True, 'reason': active['reason'], 'started_at': (now - active['elapsed']).isoformat(),
        'started_at_label': active['start'],
        'elapsed_label': dispatcher.format_dispatcher_downtime_duration(active['elapsed'].total_seconds()),
    } if active else {}


def _own_trucks(trucks, states, details, tiles):
    assignments = {}
    for record in HaulAssignment.objects.filter(
        truck__in=trucks, ended_at__isnull=True, status__in=(AssignmentStatus.ACCEPTED, AssignmentStatus.PENDING),
    ).exclude(action=HaulAssignmentAction.RELEASE).order_by('-assigned_at', '-pk'):
        assignments.setdefault(record.truck_id, record)
    groups = defaultdict(list)
    for truck in sorted(trucks, key=dispatcher_equipment_sort_key):
        assignment = assignments.get(truck.pk)
        accepted = bool(assignment and assignment.status == AssignmentStatus.ACCEPTED)
        key = str(truck.pk)
        detail = details[key]
        code = dispatcher_truck_state_code(
            is_active=True, has_open_trip=bool(detail['shift_report']['truck_shift']['in_transit']),
            has_accepted_assignment=accepted,
            has_pending_assignment=bool(assignment and not accepted),
        )
        state = dispatcher.equipment_state_ui(states, code)
        detail.update(status_label=detail['downtime'].get('reason', state['label']), status_key=state['color_group'])
        groups[assignment.excavator_id if accepted else None].append({
            'card_id': key, 'name': truck.garage_number, 'equipment_state_code': code,
            'label': detail['status_label'], 'status': detail['status_key'], **tiles[key],
        })
    return groups


def _dispatcher_board(trucks, context, now, states, details, truck_tiles):
    """Данные для штатных шаблонов пульта и карточки без общей сводки предприятия."""
    cards = context['cards']
    own_trucks = _own_trucks(trucks, states, details, truck_tiles)
    zones, garage = [], []
    for card in cards:
        key = str(card['id'])
        display_name = card['name'].removeprefix('K-')
        card['current_horizon'] = f"Гор. {card['horizon']}" if card['horizon'] else ''
        card['current_block'] = f"Блок {card['block']}" if card['block'] else ''
        if not card['open']:
            garage.append({
                'card_id': key, 'name': display_name, 'display_name': display_name,
                'status': card['color'], 'label': card['status'], 'equipment_state_code': card['equipment_state_code'],
                **dispatcher_tile_plan_fields(card['plan']),
                **card['presence_fields'],
            })
            details[key] = _excavator_detail(card)
            continue
        trucks = own_trucks.pop(card['id'], [])
        # Количество принятых назначений видит машинист. Номера сторонних машин не передаём.
        trucks.extend({'label': 'Назначена', 'status': 'blue'} for _ in range(card['assigned'] - len(trucks)))
        downtime = _active_downtime(card['active'], now)
        zone = dispatcher_complex_fields(
            equipment_id=card['id'], label=card['name'], name=display_name,
            status_key=card['color'], status_label=card['status'], state_code=card['equipment_state_code'],
            plan=card['plan'], assigned=card['assigned'], need=card['assigned'],
            shift_output={'volume_m3': card['volume'], 'dispatched_count': card['count']},
            loading_point=card['point'], horizon=card['current_horizon'], block=card['current_block'], rock=card['rock'],
            downtime=downtime, presence=card['presence_fields'],
        )
        details[zone['card_id']] = {**_excavator_detail(card), 'downtime': downtime}
        zones.append({
            **zone, **dispatcher_truck_rack_fields(trucks), 'board_truck_tiles': trucks,
            'garage_number': card['number'], 'assignment_summary': card['assignment_summary'],
        })
    if zones:
        zones, _ = dispatcher_complex_zones(zones, stable_complex_order=True, reserve_count=0)
    details['shift'] = {
        'type': 'За смену', 'label': context['organization'], 'status_label': context['shift'],
        'zone': context['date'], 'details': _rows(('Экскаваторы', len(cards)), ('В смене', context['working_count'])),
        'shift_report': {
            'metrics': _metrics(context['totals'], context['idle']),
            'charts': [{'title': 'Экскаваторы', 'type': 'log', 'rows': [
                {'label': c['name'], 'meta': f"{c['status']} · рейсов {c['count']} · простой {c['idle']}",
                 'value': f"{c['volume']} м³ · {c['tons']} т", 'percent': c['plan']['css_percent'], 'accent': c['color']}
                for c in cards
            ]}],
        },
    }
    return {
        'contractor_dispatcher_viewer': True, 'server_now': now, 'dispatcher_board_label': 'Пульт подрядчика',
        'dispatcher_base_template': 'trips/dispatcher_readonly_base.html',
        'dispatcher_page_title': 'Диспетчер подрядчика · Коппер Рисорсез',
        'dispatcher_header': {
            'active_dispatcher': True, 'active_dispatcher_initials': 'ДП',
            'active_dispatcher_name': context['organization'], 'active_role_label': 'диспетчер подрядчика',
            'active_shift_title': context['organization'], 'shift_label': context['shift'],
            'current_date': context['date'], 'current_time': _time(now),
            'clock_date': business_localtime(now).strftime('%d.%m.%Y'),
            'dispatcher_header_time_range': f"{context['start']}-{context['end']}",
        },
        'dispatcher_nav_items': [
            {'label': 'Пульт', 'href': '#board', 'active': True}, {'label': 'Отчёты', 'href': '#shift'},
        ],
        'dispatcher_dashboard': {
            'complex_zones': zones, 'stable_complex_order': True, 'excavator_garage_tiles': garage,
            'board_truck_garage_tiles': [tile for group in own_trucks.values() for tile in group],
            'equipment_cards': details,
        },
    }

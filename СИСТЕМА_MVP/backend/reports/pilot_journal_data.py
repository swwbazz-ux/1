"""Дневные строки журнала из смен, операций ЕКИС и ручных записей."""

from collections import Counter, defaultdict
from datetime import date, timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from assignments.models import HaulAssignment, HaulAssignmentAction
from assignments.tablet_usage import TABLET_FOREGROUND, TABLET_INTERACTION
from assignments.views import mining_master_reporting_shift_queryset
from core.production_time import (
    assigned_shift_open_bounds,
    business_localtime,
    production_shift_bounds,
    production_shift_context,
    production_work_date_for_shift,
)
from shifts.models import EmployeeShift, ShiftClientAction, ShiftType
from trips.dispatcher_duty import INTERVENTION_ROLES
from trips.dispatcher_header import dispatcher_shift_queryset
from trips.models import DispatcherActionLog, DispatcherActionType, DispatcherDutyTracking, DispatcherDutyWindow
from users.models import Employee, EmployeeAccess

from .dispatcher_duty import operations
from .models import PilotJournalEntry


PILOT_START = date(2026, 12, 4)
PILOT_END = date(2027, 2, 28)
PILOT_RESPONSIBLE_NAME = 'Сергеев Василий Владимирович'
SHIFT_LABELS = {ShiftType.DAY: 'День', ShiftType.NIGHT: 'Ночь'}


def clock(value):
    return business_localtime(value).strftime('%H:%M')


def shift_facts(shifts, details, now, start, end, tracking=None):
    if not shifts:
        if start > now:
            status = 'Смена ещё не началась.'
        elif tracking and tracking <= start:
            status = 'Открытие смены не зарегистрировано.'
        else:
            status = 'Нет записи о смене.'
        return [{'name': '', 'text': status}]

    facts = []
    for shift in shifts:
        parts = [f'Открытие {clock(shift.opened_at)}']
        if shift.closed_at and shift.closed_at <= now:
            action = 'Служебное закрытие' if shift.is_service_closed else 'Закрытие'
            parts.append(f'{action} {clock(shift.closed_at)}')
        else:
            parts.append('Закрытие не зарегистрировано' if now >= end else 'Смена открыта')
        parts.extend(details.get(shift.pk, ()))
        facts.append({'name': shift.employee.full_name, 'text': '. '.join(parts) + '.'})
    return facts


def master_assignment_counts(masters, now):
    if not masters:
        return Counter()

    first = min(shift.opened_at for shift in masters)
    by_employee = defaultdict(list)
    for shift in masters:
        by_employee[shift.employee_id].append(shift)
    counts = Counter()
    # Назначение хранит исполнителя. При параллельной работе в другой роли
    # отметку нельзя однозначно отнести к работе в приложении мастера.
    other_shifts = defaultdict(list)
    for employee_id, opened, closed in EmployeeShift.objects.filter(
        employee_id__in=by_employee, opened_at__lte=now,
    ).filter(Q(closed_at__gt=first) | Q(closed_at__isnull=True)).exclude(
        pk__in=[shift.pk for shift in masters],
    ).values_list('employee_id', 'opened_at', 'closed_at'):
        other_shifts[employee_id].append((opened, closed))

    # Эти роли могут менять расстановку через пульт без смены мастера.
    # У назначения нет поля с ролью автора, поэтому сомнительную запись пропускаем.
    other_access = EmployeeAccess.objects.filter(
        employee_id__in=by_employee, role__code__in=(*INTERVENTION_ROLES, 'dispatcher'),
    ).values_list('employee_id', flat=True)
    intervention = DispatcherActionLog.objects.filter(
        haul_assignment_id=OuterRef('pk'), actor_role_code__in=(*INTERVENTION_ROLES, 'observer'),
    )
    for employee_id, at in HaulAssignment.objects.filter(
        assigned_by_id__in=by_employee, assigned_at__range=(first, now),
    ).exclude(assigned_by_id__in=other_access).filter(~Exists(intervention)).values_list('assigned_by_id', 'assigned_at'):
        if any(opened <= at and (closed is None or at < closed) for opened, closed in other_shifts[employee_id]):
            continue
        owners = [
            shift for shift in by_employee[employee_id]
            if shift.opened_at <= at and (shift.closed_at is None or at < shift.closed_at)
        ]
        if len(owners) == 1:
            counts[owners[0].pk] += 1
    return counts


def master_observations(shifts, now):
    """Запись планшета уже привязана к рабочей смене, в том числе при пересменке."""
    shifts_by_id = {shift.pk: shift for shift in shifts}
    screen_seen = set()
    minutes = defaultdict(set)
    rows = DispatcherDutyWindow.objects.filter(
        shift_id__in=shifts_by_id, state=DispatcherDutyWindow.State.VISIBLE,
        window_id__in=(TABLET_FOREGROUND, TABLET_INTERACTION), started_at__lte=now,
    ).order_by().values_list('shift_id', 'window_id', 'started_at')
    for pk, kind, at in rows:
        shift = shifts_by_id[pk]
        if at < shift.opened_at or (shift.closed_at and at >= shift.closed_at):
            continue
        if kind == TABLET_INTERACTION:
            minutes[pk].add(at.replace(second=0, microsecond=0))
        else:
            screen_seen.add(pk)
    return screen_seen, minutes


def dispatcher_observations(shifts, now, tracking):
    details = {}
    counts = Counter()
    latest = {}
    if not shifts:
        return details, counts, latest
    first = min(shift.opened_at for shift in shifts)
    last = min(now, max(shift.closed_at or now for shift in shifts))
    known_titles = {*DispatcherActionType.labels, 'Изменение расстановки'}
    observed_shifts = shifts
    requested_ids = {shift.pk for shift in shifts}
    if tracking and first < tracking:
        # У старых операций нет ссылки на смену. Дежурства за границей периода
        # тоже могут пересечься, и тогда автора нельзя связать с одной сменой.
        observed_shifts = list(dispatcher_shift_queryset(open_only=False).filter(
            employee_id__in={s.employee_id for s in shifts}, opened_at__lte=last,
        ).filter(Q(closed_at__isnull=True) | Q(closed_at__gt=first)))
    for at, event, pk in operations(first, last + timedelta(microseconds=1), tracking, observed_shifts):
        if pk not in requested_ids:
            continue
        counts[pk] += 1
        latest[pk] = (at, event['title'] if event['title'] in known_titles else 'Операция в пульте')
    for shift in shifts:
        lines = []
        if counts[shift.pk] or (tracking and tracking <= shift.opened_at):
            lines.append(f'Операций в журнале {counts[shift.pk]}')
        if shift.pk in latest:
            at, title = latest[shift.pk]
            lines.append(f'{clock(at)} — {title}')
        if not tracking or shift.opened_at < tracking:
            lines.append('Полнота учёта операций за смену не подтверждена')
        details[shift.pk] = lines
    return details, counts, latest


def role_evidence(shifts, activity, phase, *, covered=False):
    if activity:
        label, brief = activity
        return {'code': 'activity', 'label': label, 'brief': brief}
    if shifts:
        return {'code': 'opening', 'label': 'Есть запись о смене'}
    if phase == 'future':
        return {'code': 'future', 'label': 'Смена предстоит'}
    if covered:
        return {'code': 'missing', 'label': 'Нет записи об открытии'}
    return {'code': 'unknown', 'label': 'Недостаточно данных'}


def pilot_responsible_employee_id():
    employees = Employee.objects.filter(full_name=PILOT_RESPONSIBLE_NAME).order_by()
    matches = list(employees.values_list('pk', flat=True)[:2])
    if len(matches) > 1:
        # If the directory contains a namesake, use the unique admin identity.
        matches = list(employees.filter(accesses__role__code='admin').values_list('pk', flat=True).distinct()[:2])
    return matches[0] if len(matches) == 1 else None


def recorded_master_assignments(responsible_id, start, end, now, logged_ids):
    """The standalone master app records confirmed assignments in its command receipts."""
    receipts = ShiftClientAction.objects.filter(
        employee_id=responsible_id, created_at__gte=start, created_at__lt=end, created_at__lte=now,
        action_type__in=('mining_master_assign_truck', 'mining_master_move_excavator'),
    ).order_by().values_list('response_payload', flat=True)
    assignment_ids = set()
    for payload in receipts:
        if not isinstance(payload, dict) or not payload.get('ok'):
            continue
        assignment_id = payload.get('assignment_id')
        if payload.get('created') is True and type(assignment_id) is int and assignment_id > 0:
            assignment_ids.add(assignment_id)
        batch = payload.get('assignment_state_ids')
        if isinstance(batch, dict):
            assignment_ids.update(value for value in batch.values() if type(value) is int and value > 0)
    ambiguous = DispatcherActionLog.objects.filter(haul_assignment_id=OuterRef('pk'), actor_role_code='observer')
    return (HaulAssignment.objects.filter(
        pk__in=assignment_ids.difference(logged_ids), assigned_by_id=responsible_id, assigned_at__gte=start,
        assigned_at__lt=end, assigned_at__lte=now,
    ).filter(~Exists(ambiguous)).select_related('assigned_by', 'truck', 'excavator').order_by('assigned_at', 'pk'))


def recorded_interventions(date_from, date_to, now, responsible_id):
    start, _ = production_shift_bounds(date_from, ShiftType.DAY)
    _, end = production_shift_bounds(date_to, ShiftType.NIGHT)
    actors = Q(actor_role_code__in=INTERVENTION_ROLES)
    if responsible_id is not None:
        actors |= Q(actor_id=responsible_id, actor_role_code__in=('dispatcher', 'mining_master', ''))
    rows = (DispatcherActionLog.objects.filter(actors, created_at__gte=start, created_at__lt=end, created_at__lte=now)
            .select_related('actor').order_by('created_at', 'pk'))
    workplaces = {'dispatcher': 'Пульт горного диспетчера', 'mining_master': 'Пульт горного мастера'}
    events = defaultdict(list)
    logged_assignments = set()

    def add(at, parts):
        shift = production_shift_context(at)
        line = ' · '.join(filter(None, (clock(at), *parts)))
        events[(shift.production_date, shift.shift_type)].append((at, line))

    for row in rows:
        if row.actor_id == responsible_id and row.haul_assignment_id:
            logged_assignments.add(row.haul_assignment_id)
        add(row.created_at, (row.actor.full_name, workplaces.get(row.actor_role_code),
                             row.target_summary, row.duty_detail, row.reason))
    if responsible_id is not None:
        for assignment in recorded_master_assignments(responsible_id, start, end, now, logged_assignments):
            operation = ('Снятие с комплекса' if assignment.action == HaulAssignmentAction.RELEASE
                         else 'Назначение на комплекс')
            add(assignment.assigned_at, (assignment.assigned_by.full_name, workplaces['mining_master'],
                                         f'{operation}: {assignment.truck} / {assignment.excavator}'))
    return {key: [line for _, line in sorted(items)] for key, items in events.items()}


def journal_days(date_from, date_to, *, now=None, include_interventions=True):
    now = now or timezone.now()
    start, _ = assigned_shift_open_bounds(date_from, ShiftType.DAY)
    _, end = assigned_shift_open_bounds(date_to, ShiftType.NIGHT)
    bounds = {'opened_at__gte': start, 'opened_at__lt': end, 'opened_at__lte': now}
    responsible_id = pilot_responsible_employee_id()
    dispatchers = list(dispatcher_shift_queryset(open_only=False).filter(**bounds)
                       .exclude(employee_id=responsible_id).order_by('opened_at', 'pk'))
    masters = list(mining_master_reporting_shift_queryset().filter(**bounds)
                   .exclude(employee_id=responsible_id).order_by('opened_at', 'pk'))
    tracking = DispatcherDutyTracking.objects.filter(pk=1).values_list('started_at', flat=True).first()
    dispatcher_details, dispatcher_counts, last_operations = dispatcher_observations(dispatchers, now, tracking)
    interventions = recorded_interventions(date_from, date_to, now, responsible_id) if include_interventions else {}
    last = min(now, max((shift.closed_at or now for shift in masters), default=now))
    master_counts = master_assignment_counts(masters, last)
    screen_seen, tablet_minutes = master_observations(masters, now)
    master_details = defaultdict(list)
    for shift in masters:
        pk = shift.pk
        if master_counts[pk]:
            master_details[pk].append(f'Изменений назначений от сотрудника — {master_counts[pk]}')
        if tablet_minutes[pk]:
            master_details[pk].append(f'Минут с действиями на планшете: {len(tablet_minutes[pk])}')
        elif pk in screen_seen:
            master_details[pk].append('Получен сигнал экрана планшета. Действия на планшете не зарегистрированы')

    def by_day(shifts):
        result = defaultdict(list)
        for shift in shifts:
            day = production_work_date_for_shift(shift.opened_at, shift.shift_type)
            result[(day, shift.shift_type)].append(shift)
        return result

    master_shifts = by_day(masters)
    dispatcher_shifts = by_day(dispatchers)
    entries = {
        (entry.work_date, entry.shift_type): entry
        for entry in PilotJournalEntry.objects.filter(work_date__range=(date_from, date_to))
    }
    days = []
    for offset in range((date_to - date_from).days + 1):
        day = date_to - timedelta(days=offset)
        slots = []
        for kind, label in SHIFT_LABELS.items():
            key = day, kind
            begins, ends = production_shift_bounds(day, kind)
            entry = entries.get(key)
            phase = 'future' if now < begins else ('live' if now < ends else 'finished')
            assignments = sum(master_counts[s.pk] for s in master_shifts[key])
            minutes = len(set().union(*(tablet_minutes[s.pk] for s in master_shifts[key])))
            master_action = None
            if assignments:
                master_action = ('Сотрудник менял назначения', f'Изменений назначений — {assignments}')
            elif minutes:
                master_action = ('Действия на планшете', f'{minutes} мин с действиями')
            dispatch_count = sum(dispatcher_counts[s.pk] for s in dispatcher_shifts[key])
            dispatcher_action = ('Есть операции в пульте', f'Операций — {dispatch_count}') if dispatch_count else None
            last_operation = max((last_operations[s.pk] for s in dispatcher_shifts[key] if s.pk in last_operations),
                                 default=None)
            slots.append({
                'last_operation': (f'{clock(last_operation[0])} — {last_operation[1].lower()}'
                                   if last_operation else ''),
                'kind': kind,
                'label': label,
                'editable': begins <= now,
                'phase': phase,
                'interventions': interventions.get(key, ()),
                'master_evidence': role_evidence(master_shifts[key], master_action, phase),
                'dispatcher_evidence': role_evidence(
                    dispatcher_shifts[key], dispatcher_action, phase,
                    covered=tracking is not None and tracking <= begins,
                ),
                'master': shift_facts(master_shifts[key], master_details, now, begins, ends),
                'dispatcher': shift_facts(dispatcher_shifts[key], dispatcher_details, now, begins, ends, tracking),
                'entry': entry,
                'driver_count': entry.driver_count if entry else None,
                'excavator_count': entry.excavator_count if entry else None,
                'has_complaints': entry is not None and (
                    entry.driver_count is not None or entry.excavator_count is not None or bool(entry.complaints)
                ),
            })
        notes = [slot['entry'] for slot in slots if slot['entry']]
        columns = (
            '\n'.join(getattr(entry, field) for entry in notes)
            for field in ('master_note', 'dispatcher_note', 'complaints', 'measures', 'conclusion')
        )
        long_text = any(len(text) > 800 or text.count('\n') > 20 for text in columns) or any(
            sum(map(len, slot['interventions'])) > 800 for slot in slots
        )
        days.append({
            'date': day, 'slots': slots, 'long_text': long_text,
            'has_complaints': any(slot['has_complaints'] for slot in slots),
            'has_measures': any(slot['entry'] and slot['entry'].measures for slot in slots),
            'has_conclusion': any(slot['entry'] and slot['entry'].conclusion for slot in slots),
        })
    return days


def published_shift_summary(entry, include_report):
    if include_report and entry and entry.publish_summary and (entry.conclusion or entry.measures):
        return {'conclusion': entry.conclusion, 'measures': entry.measures}
    return None


def public_days(days, *, include_report=False):
    # Строгий список полей. Свободный внутренний текст может содержать Ф. И. О.
    return [
        {
            'date': day['date'].isoformat(),
            'display_date': day['date'].strftime('%d.%m.%Y'),
            'slots': [
                {
                    'label': slot['label'],
                    'phase': slot['phase'],
                    'published': published_shift_summary(slot['entry'], include_report),
                    'master_evidence': slot['master_evidence'],
                    'dispatcher_evidence': slot['dispatcher_evidence'],
                    'master': [{'text': fact['text']} for fact in slot['master']],
                    'dispatcher': [{'text': fact['text']} for fact in slot['dispatcher']],
                    'driver_count': slot['driver_count'],
                    'excavator_count': slot['excavator_count'],
                }
                for slot in day['slots']
            ],
        }
        for day in days
    ]


def mark_public_complaint_counts(days):
    for day in days:
        for slot in day['slots']:
            slot['has_complaints'] = slot['driver_count'] is not None or slot['excavator_count'] is not None
        day['has_complaints'] = any(slot['has_complaints'] for slot in day['slots'])
    return days

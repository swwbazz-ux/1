"""Дневные строки журнала из смен, операций ЕКИС и ручных записей."""

from collections import Counter, defaultdict
from datetime import date, timedelta

from django.db.models import Q
from django.utils import timezone

from assignments.models import HaulAssignment
from core.production_time import (
    assigned_shift_open_bounds,
    business_localtime,
    production_shift_bounds,
    production_work_date_for_shift,
)
from shifts.models import EmployeeShift, ShiftType
from trips.dispatcher_header import dispatcher_shift_queryset
from trips.models import DispatcherDutyTracking

from .dispatcher_duty import operations
from .master_tablet_usage import master_tablet_usage_report
from .models import PilotJournalEntry


PILOT_START = date(2026, 12, 4)
PILOT_END = date(2027, 2, 28)
SHIFT_LABELS = {ShiftType.DAY: 'День', ShiftType.NIGHT: 'Ночь'}


def clock(value):
    return business_localtime(value).strftime('%H:%M')


def shift_facts(shifts, counts, count_label, now, start, end, tracking=None):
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
            action = 'Служебное закрытие' if shift.is_service_closed else 'закрытие'
            parts.append(f'{action} {clock(shift.closed_at)}')
        else:
            parts.append('закрытие не зарегистрировано' if now >= end else 'смена открыта')
        if shift.pk in counts:
            parts.append(f'{count_label} {counts[shift.pk]}')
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
        workplace_code='mining_master',
    ).values_list('employee_id', 'opened_at', 'closed_at'):
        other_shifts[employee_id].append((opened, closed))

    for employee_id, at in HaulAssignment.objects.filter(
        assigned_by_id__in=by_employee, assigned_at__range=(first, now),
    ).values_list('assigned_by_id', 'assigned_at'):
        if any(opened <= at and (closed is None or at < closed) for opened, closed in other_shifts[employee_id]):
            continue
        owners = [
            shift for shift in by_employee[employee_id]
            if shift.opened_at <= at and (shift.closed_at is None or at < shift.closed_at)
        ]
        if len(owners) == 1:
            counts[owners[0].pk] += 1
    return counts


def journal_days(date_from, date_to, *, now=None):
    now = now or timezone.now()
    start, _ = assigned_shift_open_bounds(date_from, ShiftType.DAY)
    _, end = assigned_shift_open_bounds(date_to, ShiftType.NIGHT)
    bounds = {'opened_at__gte': start, 'opened_at__lt': end, 'opened_at__lte': now}
    dispatchers = list(dispatcher_shift_queryset(open_only=False).filter(**bounds).order_by('opened_at', 'pk'))
    masters = list(EmployeeShift.objects.filter(workplace_code='mining_master', **bounds)
                   .select_related('employee').order_by('opened_at', 'pk'))
    tracking = DispatcherDutyTracking.objects.filter(pk=1).values_list('started_at', flat=True).first()
    # Сдача дежурства может завершиться позже номинальной границы смены.
    _, nominal_end = production_shift_bounds(date_to, ShiftType.NIGHT)
    operation_end = min(now, nominal_end + timedelta(days=1)) + timedelta(microseconds=1)
    dispatcher_counts = Counter({
        shift.pk: 0 for shift in dispatchers if tracking and tracking <= shift.opened_at
    })
    dispatcher_counts.update(duty_id for _, _, duty_id in operations(start, operation_end, tracking, dispatchers))
    master_counts = master_assignment_counts(masters, operation_end - timedelta(microseconds=1))
    tablet_report = master_tablet_usage_report(date_to, now, oldest=date_from)
    tablet_counts = {
        (day['date'], slot['key']): slot['count']
        for day in tablet_report['days'] for slot in day['slots'] if slot['count']
    }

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
            master_facts = shift_facts(master_shifts[key], master_counts, 'Назначений от сотрудника',
                                       now, begins, ends)
            if minutes := tablet_counts.get(key):
                master_facts.append({'name': '', 'text': f'Минут с действиями на планшете: {minutes}.'})
            slots.append({
                'kind': kind,
                'label': label,
                'editable': begins <= now,
                'master': master_facts,
                'dispatcher': shift_facts(dispatcher_shifts[key], dispatcher_counts, 'Операций в журнале',
                                          now, begins, ends, tracking),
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
        long_text = any(len(text) > 800 or text.count('\n') > 20 for text in columns)
        days.append({
            'date': day, 'slots': slots, 'long_text': long_text,
            'has_complaints': any(slot['has_complaints'] for slot in slots),
            'has_measures': any(slot['entry'] and slot['entry'].measures for slot in slots),
            'has_conclusion': any(slot['entry'] and slot['entry'].conclusion for slot in slots),
        })
    return days


def public_days(days):
    # Строгий список полей. Свободный внутренний текст может содержать Ф. И. О.
    return [
        {
            'date': day['date'].isoformat(),
            'display_date': day['date'].strftime('%d.%m.%Y'),
            'slots': [
                {
                    'label': slot['label'],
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

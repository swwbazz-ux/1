"""Данные планшетов для общего отчёта о сменах руководства."""

from collections import defaultdict
from datetime import date, timedelta

from assignments.tablet_usage import TABLET_FOREGROUND, TABLET_INTERACTION
from core.production_time import business_localtime, production_shift_bounds, production_work_date
from django.db.models import Min, Prefetch, Q
from django.shortcuts import render
from django.utils import timezone
from shifts.models import EmployeeShift, ShiftType
from trips.models import DispatcherDutyWindow

from .dispatcher_duty import (
    FEED_DAYS, WINDOW_LABELS, build_slot, clock, duration, journal_event, management_duty_view, timeline,
)
from .views import parse_filter_date


TABLET_LABELS = {
    **WINDOW_LABELS,
    'on': 'Экран подтверждён',
    'unknown': 'Нет данных с планшета',
}
TABLET_REASONS = {
    DispatcherDutyWindow.State.VISIBLE: 'Приложение было на экране хотя бы одного планшета',
    'unknown': 'Состояние экрана не подтверждено',
    'vacant': 'Нет открытой смены мастера',
}


def merge_confirmed_ranges(intervals):
    merged = []
    for first, last in sorted(intervals):
        if merged and first <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
        else:
            merged.append((first, last))
    return merged


def tablet_slot(day, kind, now, shifts):
    start, end = production_shift_bounds(day, kind)
    screen_by_shift = {}
    actions_by_minute = defaultdict(dict)
    events = []
    staff = {}
    for shift in shifts:
        first = max(shift.opened_at, start)
        last = min(shift.closed_at or now, now, end)
        if first >= last:
            continue
        screen_signals = []
        interactions = {}
        for row in shift.tablet_observations:
            if row.started_at >= last or row.last_seen_at < first:
                continue
            at = min(row.last_seen_at, last)
            if row.window_id == TABLET_FOREGROUND:
                screen_signals.append((max(row.started_at, first), at))
            else:
                minute = at.replace(second=0, microsecond=0)
                interactions[minute] = max(minute, first)
        screen_ranges = merge_confirmed_ranges((a, b) for a, b in screen_signals if a < b)
        screen_by_shift[shift.pk] = screen_ranges
        name = shift.employee.full_name
        for minute, at in interactions.items():
            employee_actions = actions_by_minute[minute]
            employee_actions[shift.employee_id] = (at, name)
        for began, stop in screen_ranges:
            until = business_localtime(stop).strftime('%H:%M:%S')
            events.append(journal_event(began, 'connection', 'Экран подтверждён', name, f'До {until}'))
        for point in sorted({a for a, b in screen_signals if a == b}):
            if not any(a <= point <= b for a, b in screen_ranges):
                events.append(journal_event(point, 'connection', 'Одиночный сигнал экрана', name))
        if screen_signals or interactions:
            seconds = sum((stop - began).total_seconds() for began, stop in screen_ranges)
            last_signal = max([stop for _, stop in screen_signals] + list(interactions.values()))
            rendered_signal = business_localtime(last_signal).strftime('%H:%M:%S')
            staff[shift.pk] = (
                f'Экран подтверждён {duration(seconds, exact=True)} · Минут с действиями {len(interactions)}'
                f' · Последний сигнал {rendered_signal}'
            )
        else:
            staff[shift.pk] = 'Нет данных с планшета'

    def confirmed_windows(shift, _stop):
        for began, ended in screen_by_shift.get(shift.pk, ()):
            yield ('tablet',), began, ended, DispatcherDutyWindow.State.VISIBLE

    windows = [
        (first, last, state, TABLET_REASONS.get(state, reason), who)
        for first, last, state, reason, who in timeline(start, end, now, start, shifts, ranges_for_shift=confirmed_windows)
    ]
    actions = []
    for _, entries in sorted(actions_by_minute.items()):
        at = min(at for at, _ in entries.values())
        if at >= end:
            continue
        names = ', '.join(name for _, name in entries.values())
        actions.append((at, journal_event(at, 'operation', 'Минута с действием на планшете', names), None))
    tablet = {'timeline': windows, 'events': events, 'staff': staff, 'labels': TABLET_LABELS}
    return build_slot(day, kind, now, start, shifts, actions, tablet=tablet)


def master_tablet_usage_report(day, now, *, oldest=None, first_available=None):
    oldest = oldest or day
    start, _ = production_shift_bounds(oldest, ShiftType.DAY)
    _, end = production_shift_bounds(day, ShiftType.NIGHT)
    observations = DispatcherDutyWindow.objects.filter(
        window_id__in=(TABLET_FOREGROUND, TABLET_INTERACTION),
        state=DispatcherDutyWindow.State.VISIBLE,
        started_at__lt=end,
        last_seen_at__gte=start,
    )
    shifts = list(
        EmployeeShift.objects.filter(workplace_code='mining_master', opened_at__lt=end, opened_at__lte=now)
        .filter(Q(closed_at__isnull=True) | Q(closed_at__gt=start))
        .select_related('employee', 'opened_by', 'closed_by')
        .prefetch_related(Prefetch('duty_windows', queryset=observations, to_attr='tablet_observations'))
        .order_by('opened_at', 'pk')
    )
    days = []
    for offset in range((day - oldest).days + 1):
        current = day - timedelta(days=offset)
        slots = [
            tablet_slot(current, kind, now, shifts)
            for kind in (ShiftType.NIGHT, ShiftType.DAY)
            if production_shift_bounds(current, kind)[0] <= now
        ]
        days.append({'date': current, 'slots': slots})
    return {
        'date': production_work_date(now), 'days': days, 'now_clock': clock(now),
        'as_of': business_localtime(now),
        'next_before': oldest.isoformat() if days and first_available and oldest > first_available else '',
    }


@management_duty_view
def management_master_tablet_usage(request, access):
    now = timezone.now()
    today = production_work_date(now)
    min_date = date(2, 1, 1)
    selected = parse_filter_date(request.GET.get('date'))
    before = parse_filter_date(request.GET.get('before'))
    since = parse_filter_date(request.GET.get('since'))
    first_shift = EmployeeShift.objects.filter(workplace_code='mining_master').aggregate(first=Min('opened_at'))['first']
    first_available = max(min_date, min(today, production_work_date(first_shift))) if first_shift else today
    if selected:
        newest = oldest = min(max(selected, min_date), today)
    else:
        newest = min(today, max(before, min_date) - timedelta(days=1)) if before else today
        oldest = max(first_available, newest - timedelta(days=FEED_DAYS - 1))
        if since:
            oldest = max(oldest, min(since, newest))

    report = master_tablet_usage_report(newest, now, oldest=oldest, first_available=first_available)
    partial = request.GET.get('partial') == '1'
    if selected:
        report['date'] = newest
        report['next_before'] = ''
    elif before and not partial:
        latest = master_tablet_usage_report(today, now)
        report['days'] = latest['days'] + [day for day in report['days'] if day['date'] < today]
    context = {
        'access': access, 'report': report, 'selected_date': report['date'], 'today': today,
        'archive_page': bool(selected or before), 'duty_title': 'Смены горных мастеров',
        'duty_tab': 'master_tablet_usage', 'duty_archive_route': 'management_master_tablet_usage',
        'duty_device': 'Планшет', 'duty_device_genitive': 'планшета',
        'duty_activity': 'Минуты с действиями', 'duty_activity_count': 'Минут с действиями',
        'duty_activity_filter': 'Только действия с планшета', 'duty_last_activity': 'последняя отметка',
        'duty_upcoming': 'Смена предстоит',
    }
    template = 'reports/includes/dispatcher_duty_slots.html' if partial else 'reports/master_tablet_usage.html'
    return render(request, template, context)

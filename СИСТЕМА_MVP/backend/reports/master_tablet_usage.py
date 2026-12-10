"""Отчёт руководства о работе с приложением горного мастера."""

from datetime import date, timedelta

from assignments.tablet_usage import TABLET_FOREGROUND, TABLET_INTERACTION
from core.production_time import business_localtime, production_shift_bounds, production_work_date
from django.db.models import Prefetch, Q
from django.shortcuts import render
from django.utils import timezone
from shifts.models import EmployeeShift, ShiftType
from trips.models import DispatcherDutyWindow

from .dispatcher_duty import duration, management_duty_view
from .views import parse_filter_date


def merge_confirmed_ranges(intervals):
    merged = []
    for first, last in sorted(intervals):
        if merged and first <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
        else:
            merged.append((first, last))
    return merged


def tablet_row(shift, start, end, now):
    first = max(shift.opened_at, start)
    last = min(shift.closed_at or now, now, end)
    if first >= last:
        return None

    screen_signals = [
        (max(row.started_at, first), min(row.last_seen_at, last))
        for row in shift.tablet_observations
        if row.window_id == TABLET_FOREGROUND
        and row.started_at < last
        and row.last_seen_at >= first
    ]
    screen_ranges = merge_confirmed_ranges((a, b) for a, b in screen_signals if a < b)
    interactions = sorted(
        {
            min(row.last_seen_at, last).replace(second=0, microsecond=0)
            for row in shift.tablet_observations
            if row.window_id == TABLET_INTERACTION
            and row.started_at < last
            and row.last_seen_at >= first
        }
    )
    seconds = sum((stop - began).total_seconds() for began, stop in screen_ranges)
    width = (end - start).total_seconds()

    parts = []

    def add_part(state, began, stop):
        if began < stop:
            parts.append({"state": state, "width": (stop - began).total_seconds() * 100 / width})

    add_part("no-shift", start, first)
    cursor = first
    for began, stop in screen_ranges:
        add_part("unknown", cursor, began)
        add_part("on", began, stop)
        cursor = stop
    add_part("unknown", cursor, last)
    cutoff = min(now, end)
    add_part("no-shift", last, cutoff)
    add_part("future", cutoff, end)

    marks = [
        {"time": business_localtime(at), "left": max(0, (at - start).total_seconds()) * 100 / width}
        for at in interactions
    ]
    return {
        "employee": shift.employee.full_name,
        "opened": business_localtime(first),
        "closed": business_localtime(last),
        "has_signals": bool(screen_signals),
        "last_signal": business_localtime(max(stop for _, stop in screen_signals))
        if screen_signals
        else None,
        "screen_duration": duration(seconds, exact=True),
        "screen_intervals": [
            (business_localtime(a), business_localtime(b)) for a, b in screen_ranges
        ],
        "interaction_minutes": len(interactions),
        "parts": parts,
        "marks": marks,
    }


def master_tablet_usage_report(day, now):
    start, _ = production_shift_bounds(day, ShiftType.DAY)
    _, end = production_shift_bounds(day, ShiftType.NIGHT)
    observations = DispatcherDutyWindow.objects.filter(
        window_id__in=(TABLET_FOREGROUND, TABLET_INTERACTION),
        state=DispatcherDutyWindow.State.VISIBLE,
        started_at__lt=end,
        last_seen_at__gte=start,
    )
    shifts = list(
        EmployeeShift.objects.filter(workplace_code="mining_master", opened_at__lt=end)
        .filter(Q(closed_at__isnull=True) | Q(closed_at__gt=start))
        .select_related("employee")
        .prefetch_related(
            Prefetch("duty_windows", queryset=observations, to_attr="tablet_observations")
        )
        .order_by("employee__full_name", "opened_at", "pk")
    )
    groups = []
    for key, label in ((ShiftType.DAY, "Первая смена"), (ShiftType.NIGHT, "Вторая смена")):
        first, last = production_shift_bounds(day, key)
        groups.append(
            {
                "key": key,
                "label": label,
                "start": first,
                "end": last,
                "future": now <= first,
                "rows": [
                    row
                    for shift in shifts
                    if (row := tablet_row(shift, first, last, now)) is not None
                ],
            }
        )
    return groups


@management_duty_view
def management_master_tablet_usage(request, access):
    now = timezone.now()
    today = production_work_date(now)
    selected = parse_filter_date(request.GET.get("date")) or today
    earliest = date(2, 1, 1)
    day = min(max(selected, earliest), today)
    return render(
        request,
        "reports/master_tablet_usage.html",
        {
            "access": access,
            "selected_date": day,
            "today": today,
            "previous_date": day - timedelta(days=1) if day > earliest else None,
            "next_date": day + timedelta(days=1) if day < today else None,
            "groups": master_tablet_usage_report(day, now),
            "as_of": business_localtime(now),
        },
    )

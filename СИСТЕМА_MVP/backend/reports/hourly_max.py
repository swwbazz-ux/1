"""Почасовая форма заказчика по времени погрузки экскаватора."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Q
from django.utils import timezone

from core.production_time import assigned_shift_open_bounds, business_localtime, production_shift_bounds
from downtimes.models import DowntimeEvent
from references.models import Equipment
from shifts.models import EmployeeShift, PlanAssignmentStatus, PlanCalculationMode, ShiftType
from shifts.services import active_equipment_shift_plans, calculate_group_load_plans, equipment_is_excavator
from trips.models import Trip, TripStatus

from .dispatcher_shift_forms import ZERO, effective_dump_point, natural_key
from .hourly_grid import GRID_STATUSES


# Последний срез отправляют в 20/08, но погрузки следующей смены в него не входят.
WORK_HOURS = (2, 4, 6, 8, 10, 11)
REPAIR_STATES = {'maintenance', 'repair', 'breakdown'}


def _shift_plans(equipment, day, shift_type, loads, start, until):
    """Одно значение плана на машину, даже при смене машиниста."""
    ids = set(equipment)
    first, last = assigned_shift_open_bounds(day, shift_type)
    shifts = EmployeeShift.objects.filter(
        shift_type=shift_type, equipment_id__in=ids,
        opened_at__gte=first, opened_at__lt=min(last, until),
    ).filter(Q(closed_at__isnull=True) | Q(closed_at__gt=start)).order_by('-opened_at', '-pk').values_list(
        'equipment_id', 'plan_status', 'plan_calculation_mode', 'plan_value',
    )
    staffed = set()
    plans = {}
    for pk, status, mode, value in shifts:
        staffed.add(pk)
        if status == PlanAssignmentStatus.ASSIGNED and mode == PlanCalculationMode.VOLUME and value:
            plans.setdefault(pk, value)
    for pk, value in active_equipment_shift_plans(day, shift_type).filter(
        equipment_id__in=ids, plan_volume_m3__gt=0,
    ).values_list('equipment_id', 'plan_volume_m3'):
        plans.setdefault(pk, value)
    group_plans = calculate_group_load_plans(
        [equipment[pk] for pk in ids - plans.keys() - staffed], day, shift_type,
        loads, equipment_field='excavator_id', group_cutoff=until,
    )
    for pk, plan in group_plans.items():
        if plan['calculation_mode'] == PlanCalculationMode.VOLUME and plan['plan_value']:
            plans[pk] = plan['plan_value']
    return plans, staffed


def _note(kind, name, start, end):
    minutes = max(1, round((end - start).total_seconds() / 60))
    h, m = divmod(minutes, 60)
    duration = ' '.join(part for part in (f'{h} ч' if h else '', f'{m} мин' if m else '') if part)
    return {'kind': kind, 'text': f'{duration} {name} {start:%H:%M}–{end:%H:%M}'}


def _times(events, start, until, *, working):
    """Разбить пересечения на непересекающиеся отрезки. Обед только по событию."""
    stops = []
    for event in events:
        left = max(start, business_localtime(event.started_at))
        right = min(until, business_localtime(event.ended_at) if event.ended_at else until)
        if left >= right:
            continue
        name = event.reason.name.strip()
        if event.reason.effective_equipment_state_code in REPAIR_STATES:
            kind = 'repair'
        elif name.casefold() == 'обед':
            kind = 'lunch'
        else:
            kind = 'bvr' if 'бвр' in name.casefold() else 'stop'
        stops.append((left, right, kind, name))

    boundaries = sorted({t for left, right, *_ in stops for t in (left, right)})
    order = {'repair': 0, 'lunch': 1, 'bvr': 2, 'stop': 3}
    periods = []
    for a, b in zip(boundaries, boundaries[1:]):
        active = [s for s in stops if s[0] <= a and s[1] >= b]
        if not active:
            continue
        _, _, kind, name = min(active, key=lambda s: order[s[2]])
        if periods and periods[-1][3] == a and periods[-1][:2] == (kind, name):
            a = periods.pop()[2]
        periods.append((kind, name, a, b))

    seconds = defaultdict(int)
    notes = []
    for kind, name, a, b in periods:
        seconds[kind] += int((b - a).total_seconds())
        notes.append(_note(kind, name, a, b))
    available = max(0, int((until - start).total_seconds()))
    work = max(0, available - sum(seconds.values())) if working else 0
    return notes, [work, seconds['repair'], seconds['stop'] + seconds['bvr']]


def _number(value, places=0):
    return str(value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)).replace('.', ',')


def _figures(plan, amounts, times, hours, *, total=False):
    actual = sum(amounts, ZERO)
    deviation = actual - plan * hours / WORK_HOURS[-1]
    return {
        'plan': _number(plan) if plan else '',
        'amounts': [_number(n) if n else '' for n in amounts],
        'actual': _number(actual) if actual else '',
        'deviation': _number(deviation, 1 if total else 0) if plan or actual else '',
        'times': [_number(Decimal(n) / 3600, 2) if n else '' for n in times],
    }


def build_hourly_max(day, shift_type, cut=None, *, now=None):
    now = business_localtime(now or timezone.now())
    start, end = production_shift_bounds(day, shift_type)
    work_start = start + timedelta(hours=1)
    deadlines = [work_start + timedelta(hours=2 * i) for i in range(1, len(WORK_HOURS) + 1)]
    choices = [(str(i), f'{at:%H:%M}') for i, at in enumerate(deadlines, 1)]
    ends = [min(at, end) for at in deadlines]
    if cut not in dict(choices):
        cut = str(max(1, sum(bound <= now for bound in ends)))
    cutoff = ends[int(cut) - 1]
    until = min(cutoff, now)
    hours = Decimal(max(0, int((until - work_start).total_seconds()))) / 3600
    loads = Trip.objects.filter(
        Q(loaded_at__gte=start, loaded_at__lt=until)
        | Q(loaded_at__isnull=True, created_at__gte=start, created_at__lt=until),
    ).filter(Q(status__in=GRID_STATUSES) | Q(status=TripStatus.ACTIVE, loaded_at__isnull=False))
    machines = {
        e.pk: e for e in Equipment.objects.filter(is_active=True).select_related('equipment_type', 'model')
        if equipment_is_excavator(e)
    }
    amounts = defaultdict(lambda: [ZERO] * len(ends))
    points = defaultdict(dict)
    missing_volume = 0
    for trip in loads.select_related(
        'excavator__model', 'actual_dump_point', 'assigned_dump_point', 'dump_point',
    ).order_by('loaded_at', 'created_at', 'pk'):
        pk = trip.excavator_id
        machines.setdefault(pk, trip.excavator)
        loaded = trip.loaded_at or trip.created_at
        slot = next(i for i, bound in enumerate(ends) if loaded < bound)
        amounts[pk][slot] += trip.volume_m3 or ZERO
        missing_volume += int(trip.volume_m3 is None)
        points[pk][effective_dump_point(trip).name] = None

    events = defaultdict(list)
    for event in DowntimeEvent.objects.filter(
        Q(ended_at__gt=work_start) | Q(ended_at__isnull=True), started_at__lt=until,
    ).select_related('equipment__equipment_type', 'equipment__model', 'reason__equipment_state').order_by('started_at', 'pk'):
        if equipment_is_excavator(event.equipment):
            machines.setdefault(event.equipment_id, event.equipment)
            events[event.equipment_id].append(event)

    plans, staffed = _shift_plans(machines, day, shift_type, loads, start, until)
    has_data = until > start and bool(points or staffed or (until > work_start and events))
    rows = []
    sum_plan = ZERO
    sum_amounts = [ZERO] * len(ends)
    sum_times = [0, 0, 0]
    for e in sorted(machines.values(), key=lambda e: (not e.is_own, natural_key(e.garage_number))):
        pk = e.pk
        plan = plans.get(pk, ZERO)
        notes, times = _times(events.get(pk, ()), work_start, until, working=pk in staffed or pk in points)
        full_repair = times[1] > 0 and times[1] == int((until - work_start).total_seconds()) and pk not in points
        rows.append({
            'name': f'Экс№{e.garage_number}' if e.garage_number.isdigit() else e.garage_number,
            'model': e.model.name if e.model_id else '',
            'style': 'repair' if full_repair else ('' if e.is_own else 'contract'),
            'points': ', '.join(points.get(pk, ())),
            'notes': notes,
            **_figures(plan, amounts[pk], times, hours),
        })
        sum_plan += plan
        sum_amounts = [a + b for a, b in zip(sum_amounts, amounts[pk])]
        sum_times = [a + b for a, b in zip(sum_times, times)]
    return {
        'date_value': day.isoformat(), 'day': day, 'number': 1 if shift_type == ShiftType.DAY else 2,
        'meta': {'shift_type': shift_type, 'time_range': f'{start:%H:%M}–{end:%H:%M}'},
        'cut': cut, 'choices': choices, 'as_of': max(start, until), 'partial': now < cutoff,
        'rows': rows, 'total': _figures(sum_plan, sum_amounts, sum_times, hours, total=True),
        'missing_volume': missing_volume, 'has_data': has_data,
    }

"""Published fleet at a production date. No daily copies, draft creation or live seat sync."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import groupby

from django.db.models import F, Window
from django.db.models.functions import RowNumber

from core.production_time import business_localtime, production_day_bounds, production_work_date
from references.models import Equipment
from users.models import AdminActionLog, Employee

from .crew_watch_swap import SWAP_ACTION
from .models import CrewPlan, CrewPlanSlot, CrewPlanStatus


@dataclass(frozen=True)
class Edition:
    key: str
    label: str
    watch: str
    published: datetime | None
    cutoff: datetime
    plans: dict
    fleet: dict


def _last_per_category(query):
    return query.annotate(
        place=Window(RowNumber(), partition_by='role_id', order_by=[F('published_at').desc(), F('pk').desc()]),
    ).filter(place=1)


def _minute(moment):
    return moment.replace(second=0, microsecond=0)


def _plan_seats(plans, include_equipment):
    """Fetch identifiers once. Only look up names for the requested edition."""
    category = {plan['pk']: plan['role__code'] for plan in plans}
    slots = list(CrewPlanSlot.objects.filter(plan_id__in=category).order_by().values_list(
        'plan_id', 'equipment_id', 'shift_type', 'employee_id', 'reported_employee_id', 'secondary_employee_id',
    ))
    equipment = Equipment.objects.select_related('equipment_type', 'model').in_bulk({slot[1] for slot in slots})
    seats = defaultdict(dict)
    for plan, machine_id, shift, primary, reported, secondary in slots:
        machine = equipment[machine_id]
        if include_equipment(machine, category[plan]):
            seats[plan].setdefault(machine, {})[shift] = (reported or primary, secondary)
    return seats


def _visible_crew(active, seats):
    # Categories are in publication order. A later one owns a reclassified
    # machine, even when the people within either category did not change.
    return {
        equipment: (role, shifts)
        for role, plan in active.items()
        for equipment, shifts in seats[plan].items()
    }


def editions_for_day(day, roles, *, now, include_equipment):
    """Start with at most one earlier revision per category. Replay just this day's changes.

    The time picker gives the state at the end of a minute, so importing several
    categories together does not normally produce a series of half-built reports.
    """
    start, end = production_day_bounds(day)
    stop = min(end, now + timedelta(microseconds=1))
    plans = CrewPlan.objects.filter(
        status__in=(CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED),
        role__code__in=roles, housing_preparation__isnull=True,
        work_date__lte=day, published_at__lt=stop,
    ).values('pk', 'role__code', 'published_at').order_by('published_at', 'pk')
    swaps = AdminActionLog.objects.filter(
        action_code=SWAP_ACTION, object_type='HousingPreparation', created_at__lt=stop,
    ).values('created_at', 'new_value', 'old_value').order_by('created_at', 'pk')
    prior = swaps.filter(created_at__lt=start).last()
    if prior:
        plans = plans.filter(published_at__gte=prior['created_at'])
    watch = prior['new_value'] if prior else ''
    previous = list(_last_per_category(plans.filter(published_at__lt=start)))
    changes = list(plans.filter(published_at__gte=start))
    handovers = list(swaps.filter(created_at__gte=start))
    if not prior:
        next_swap = handovers[0] if handovers else AdminActionLog.objects.filter(
            action_code=SWAP_ACTION, object_type='HousingPreparation', created_at__gte=stop,
        ).order_by('created_at', 'pk').values('old_value').first()
        if next_swap:
            watch = next_swap['old_value']

    seats = _plan_seats(previous + changes, include_equipment)
    active = {item['role__code']: item['pk'] for item in previous}
    published = previous[-1]['published_at'] if previous else None
    editions = []
    # Process a handover first when a publication has the exact same timestamp.
    events = [(item['created_at'], item) for item in handovers]
    events.extend((item['published_at'], item) for item in changes)
    events.sort(key=lambda event: event[0])
    if active and (not events or events[0][0] > start):
        editions.append(Edition('start', 'На начало суток', watch, published, start, active.copy(),
                                _visible_crew(active, seats)))
    for minute, group in groupby(events, key=lambda event: _minute(event[0])):
        handover = False
        for moment, item in group:
            if 'created_at' in item:
                # The swap only prepares drafts. Never fill gaps with outgoing crews.
                active.clear()
                watch, published, handover = item['new_value'], None, True
            else:
                active.pop(item['role__code'], None)
                active[item['role__code']] = item['pk']
                published = moment
        fleet = _visible_crew(active, seats)
        if editions and not handover and fleet == editions[-1].fleet:
            continue
        local = business_localtime(minute)
        label = local.strftime('%H:%M' if local.date() == day else '%d.%m в %H:%M')
        editions.append(Edition(local.strftime('%H%M'), label, watch, published,
                                min(stop, minute + timedelta(minutes=1)), active.copy(), fleet))
    if not editions:
        return [Edition('', '', watch, None, stop, {}, {})]
    # The default also reflects repairs made later than the final publication.
    editions[-1] = replace(editions[-1], key='', cutoff=stop)
    return [editions[-1]] + [item for item in reversed(editions[:-1]) if item.plans]


def earliest_day(roles, now):
    first = CrewPlan.objects.filter(
        status__in=(CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED),
        role__code__in=roles, housing_preparation__isnull=True,
        work_date__lte=production_work_date(now), published_at__lte=now,
    ).order_by('published_at').values_list('published_at', flat=True).first()
    return production_work_date(first) if first else None


def _repair_states(equipment_ids, cutoff):
    """Prefer the last recorded state, else the old value of the next transition."""
    events = AdminActionLog.objects.filter(
        object_type='Equipment', action='Техника · ремонт', object_id__in=map(str, equipment_ids),
    ).order_by('created_at', 'pk').values_list('object_id', 'created_at', 'old_value', 'new_value')
    states = {}
    for key, moment, old, new in events:
        if moment < cutoff:
            states[int(key)] = new == 'В ремонте'
        else:
            states.setdefault(int(key), old == 'В ремонте')
    return states


def published_equipment(edition, *, current=False):
    """Inactive people and retired machines still belong to their original report."""
    people = {pk for _, shifts in edition.fleet.values() for pair in shifts.values() for pk in pair if pk}
    names = dict(Employee.objects.filter(pk__in=people).values_list('pk', 'full_name'))
    repairs = _repair_states([machine.pk for machine in edition.fleet], edition.cutoff)
    machines = defaultdict(list)
    for machine, (role, shifts) in edition.fleet.items():
        crew = {shift: (names.get(main), names.get(partner)) for shift, (main, partner) in shifts.items()}
        repair = repairs.get(machine.pk, current and machine.is_in_repair)
        machines[role].append((machine, crew, repair))
    return machines

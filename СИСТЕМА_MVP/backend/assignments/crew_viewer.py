"""Read-only projection of the two production shifts for the employee app."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from users.models import Employee

from .crew_activity import staff_records, visible_category
from .crew_categories import CATEGORY_LABELS, SECONDARY_LABELS, SECONDARY_SEATS, crew_equipment_number
from .crew_excel_import import CREW_EXPORT_TYPES, CREW_TRUCK_TYPES
from .crew_history import published_equipment
from .deputy_views import (
    CREW_REPORT_ROLES,
    _crew_excel_type,
    _employee_short_name,
    _natural_equipment_sort_key,
)
from .models import WorkShiftType


@dataclass(frozen=True)
class Occupant:
    person: Employee
    label: str
    state: str
    at: datetime


def _current_events(day, now):
    """Use recorded operator shifts and accepted standing assignments, never unconfirmed moves."""
    assignments, shifts = staff_records(day, now, current=True)
    for item in assignments:
        yield item, Occupant(item.employee, 'Назначен', 'assigned', item.effective)
    for item in shifts:
        if item.closed_at and item.closed_at <= now:
            yield item, Occupant(item.employee, 'Смена закрыта', 'closed', item.closed_at)
        else:
            yield item, Occupant(item.employee, 'Смена открыта', 'open', item.opened_at)


def _live_seats(day, now, machines, reserved_ids):
    live = {}
    for item, occupant in _current_events(day, now):
        eq = item.equipment
        code = visible_category(eq)
        if not code:
            continue
        key = (eq.pk, item.shift_type)
        previous = live.get(key)
        if previous and occupant.state == 'closed' and (previous.state == 'open' or previous.at > occupant.at):
            continue
        if eq.pk not in machines or machines[eq.pk][0] != code:
            machines[eq.pk] = (code, eq, {}, eq.is_in_repair)
        if occupant.state == 'closed' and occupant.person.pk in reserved_ids:
            continue
        live[key] = occupant
    # Keep one current seat after a move. Earlier closed stints belong to history.
    latest = {}
    for (machine, shift), occupant in live.items():
        key = occupant.person.pk, shift
        rank = (occupant.state == 'open', occupant.at, occupant.state == 'assigned')
        if key not in latest or rank > latest[key][0]:
            latest[key] = rank, machine
    locations = {key: value[1] for key, value in latest.items()}
    for (machine, shift), occupant in list(live.items()):
        if locations.get((occupant.person.pk, shift), machine) != machine:
            del live[machine, shift]
    return live, locations


def _seat(names, ids, code, machine_id, shift, live, locations, viewer_id, reported):
    primary, secondary = names
    primary_id, secondary_id = ids
    actual = live.get((machine_id, shift))
    # Either member of an approved pair may open the one equipment shift.
    partner_activity = None
    if actual and actual.state in ('open', 'closed') and actual.person.pk == secondary_id:
        partner_activity, actual = actual, None
    if actual:
        if actual.person.pk != primary_id:
            secondary = None
        primary, primary_id = actual.person.full_name, actual.person.pk
    elif primary and locations.get((primary_id, shift), machine_id) != machine_id:
        primary = None
        if not partner_activity:
            secondary = None
    if secondary and locations.get((secondary_id, shift), machine_id) != machine_id:
        secondary = None
    return {
        'name': _employee_short_name(primary),
        'mine': bool(primary and primary_id == viewer_id),
        'secondary': _employee_short_name(secondary),
        'secondary_mine': bool(secondary and secondary_id == viewer_id),
        'secondary_label': SECONDARY_LABELS[SECONDARY_SEATS[code]],
        'secondary_state': partner_activity.state if partner_activity else '',
        'secondary_status': partner_activity.label if partner_activity else '',
        'state': actual.state if actual else '',
        'label': actual.label if actual else (
            'По факту' if (machine_id, shift, primary_id) in reported else 'По расстановке'
        ),
    }


def crew_groups(edition, *, day, now, current, viewer_id, activity=None, reserved_ids=()):
    published = published_equipment(edition, current=current)
    machines = {
        equipment.pk: (code, equipment, slots, repair)
        for code, rows in published.items() for equipment, slots, repair in rows
        if not current or (equipment.is_active and equipment.equipment_type.is_active)
    }
    live, locations = _live_seats(day, now, machines, reserved_ids) if current else ({}, {})
    if activity:
        activity.add_machines(machines, edition.cutoff)
    groups = defaultdict(list)
    for code, equipment, slots, repair in sorted(machines.values(), key=lambda row: _natural_equipment_sort_key(row[1])):
        number = crew_equipment_number(equipment)
        ids = edition.fleet.get(equipment, (None, {}))[1]
        seats = []
        for shift in WorkShiftType.values:
            pair = ids.get(shift, (None, None))
            seat = _seat(slots.get(shift, (None, None)), pair, code, equipment.pk, shift,
                         live, locations, viewer_id, edition.reported)
            if activity:
                activity.decorate(seat, equipment, shift, pair, viewer_id)
            seats.append(seat)
        groups[code].append({
            'number': '' if code == 'crew_roller' and number == CREW_EXPORT_TYPES[code] else number,
            'kind': _crew_excel_type(code, equipment),
            'repair': repair,
            'seats': seats,
        })
    # Match the deputy's image export, retaining garage-number order within each family.
    if 'driver' in groups:
        truck_order = {label: rank for rank, label in enumerate(CREW_TRUCK_TYPES.values())}
        groups['driver'].sort(key=lambda row: truck_order[row['kind']])
    return [
        {'code': code, 'label': CATEGORY_LABELS[code], 'rows': groups[code]}
        for code in CREW_REPORT_ROLES if groups[code]
    ]

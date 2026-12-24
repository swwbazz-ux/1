"""Employee crew history. Reuse the durable assignment and shift intervals, including closed ones."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from django.db.models import Q
from django.db.models.functions import Coalesce

from core.production_time import assigned_shift_open_bounds, business_localtime, production_day_bounds
from references.models import Equipment
from shifts.models import EmployeeShift
from users.excavator_machine_access import BOARD_ACTOR_PREFIX, MACHINE_ACTOR_PREFIX
from users.models import AdminActionLog, Employee

from .crew_categories import SECONDARY_LABELS, SECONDARY_SEATS, crew_equipment_number
from .crew_excel_import import CREW_EXPORT_TYPES
from .crew_history import _repair_states
from .crew_watch_swap import SWAP_ACTION
from .deputy_views import CREW_REPORT_ROLES, _crew_excel_equipment, _crew_excel_type, _employee_short_name
from .models import AssignmentStatus, EquipmentAssignment, WorkShiftType


TYPE_CODES = {CREW_EXPORT_TYPES[code].casefold(): code for code in CREW_REPORT_ROLES}


def visible_category(equipment):
    code = TYPE_CODES.get(equipment.equipment_type.name.casefold())
    if code and _crew_excel_equipment(equipment, code):
        return code


def staff_records(day, now, *, current):
    """Use the declared production shift, including early starts and the night after midnight."""
    periods = Q()
    for shift in WorkShiftType.values:
        start, end = assigned_shift_open_bounds(day, shift)
        periods |= Q(shift_type=shift, opened_at__gte=start, opened_at__lt=end)
    shifts = EmployeeShift.objects.filter(
        periods, opened_at__lte=now, workplace_code__in=('', *CREW_REPORT_ROLES),
    )
    start, end = production_day_bounds(day)
    assignments = EquipmentAssignment.objects.annotate(
        effective=Coalesce('accepted_at', 'assigned_at'),
    ).filter(
        role__code__in=CREW_REPORT_ROLES, status=AssignmentStatus.ACCEPTED,
        shift__isnull=True, shift_type__in=WorkShiftType.values,
        effective__lt=end, effective__lte=now,
    )
    swaps = AdminActionLog.objects.filter(
        action_code=SWAP_ACTION, object_type='HousingPreparation', created_at__lte=now,
    ).order_by('created_at', 'pk').values_list('created_at', flat=True)
    if current:
        assignments = assignments.within_watch(now).filter(ended_at__isnull=True)
        swap = swaps.last()
        if swap:
            assignments = assignments.filter(effective__gte=swap)
            shifts = shifts.filter(opened_at__gte=swap)
    else:
        assignments = assignments.within_watch(start).filter(Q(ended_at__isnull=True) | Q(ended_at__gt=start))
        prior = swaps.filter(created_at__lt=start).last()
        if prior:
            assignments = assignments.filter(effective__gte=prior)

    def with_names(query, *dates):
        if current:
            query = query.filter(equipment__is_active=True, equipment__equipment_type__is_active=True)
        return query.filter(
            equipment__is_own=True, equipment__contractor_organization__isnull=True,
        ).exclude(
            Q(employee__personnel_number__startswith=MACHINE_ACTOR_PREFIX)
            | Q(employee__personnel_number__startswith=BOARD_ACTOR_PREFIX)
        ).select_related('equipment__equipment_type', 'equipment__model', 'employee').only(
            'equipment__garage_number', 'equipment__equipment_type__name', 'equipment__model__name',
            'equipment__is_in_repair', 'equipment__is_own', 'equipment__contractor_organization_id',
            'employee__full_name', 'shift_type', *dates,
        )

    return (
        with_names(assignments, 'ended_at', 'planned_ends_at').order_by('effective', 'pk'),
        with_names(shifts, 'opened_at', 'closed_at').order_by('opened_at', 'pk'),
    )


@dataclass(frozen=True)
class Period:
    code: str
    equipment: Equipment
    shift: str
    person_id: int
    name: str
    start: datetime
    end: datetime | None
    worked: bool

    @property
    def machine(self):
        kind = _crew_excel_type(self.code, self.equipment)
        number = crew_equipment_number(self.equipment)
        return kind if number == kind or not number else f'{kind} № {number}'


def _periods(day, now, handovers):
    start, end = production_day_bounds(day)
    assignments, shifts = staff_records(day, now, current=False)
    for worked, records in ((False, assignments), (True, shifts)):
        for row in records:
            code = visible_category(row.equipment)
            if not code:
                continue
            if worked:
                begin, finish = row.opened_at, row.closed_at
            else:
                begin = row.effective
                # A watch swap retires standing assignments, not shifts actually recorded.
                next_swap = min((t for t in handovers if t > begin), default=None)
                limits = (row.ended_at, row.planned_ends_at, next_swap)
                finish = min((t for t in limits if t), default=None)
                if finish and (finish <= start or finish < begin):
                    continue
                if finish and finish > end:
                    finish = None
            yield Period(code, row.equipment, row.shift_type, row.employee_id,
                         _employee_short_name(row.employee.full_name), begin,
                         finish if finish and finish <= now else None, worked)


def _key(moment):
    return business_localtime(moment).strftime('event-%Y%m%d%H%M%S%f')


def _clock(moment, day, *, seconds=False):
    local = business_localtime(moment)
    pattern = '%H:%M:%S' if seconds else '%H:%M'
    return local.strftime(pattern if local.date() == day else '%d.%m ' + pattern)


def _event(day, moment, kind, title, *, period=None, previous=None):
    entry = {
        'key': _key(moment), 'moment': moment, 'time': _clock(moment, day, seconds=True),
        'kind': kind, 'title': title,
    }
    if period:
        entry.update(
            name=period.name, machine=period.machine, category=period.code,
            shift='День' if period.shift == WorkShiftType.SHIFT_1 else 'Ночь',
        )
        if previous:
            entry.update(previous=previous.machine, from_category=previous.code)
    return entry


def _publication_events(day, editions):
    """Report times are publication times. Never invent work hours for a manual fact."""
    changes = []
    previous = {}
    for edition in reversed(editions):
        current = {}
        for equipment, (code, slots) in edition.fleet.items():
            for shift, (primary, partner) in slots.items():
                if (equipment.pk, shift, primary) in edition.reported:
                    current[primary, shift, 'report'] = code, equipment
                if partner:
                    current[partner, shift, 'partner'] = code, equipment
        if edition.handover:
            previous = {}
        if edition.effective_at and edition.published:
            for key, place in (previous | current).items():
                before = previous.get(key)
                if before != current.get(key):
                    changes.append((edition.effective_at, key, place, before, key in current))
        previous = current
    names = dict(Employee.objects.filter(pk__in={key[0] for _, key, *_ in changes}).values_list('pk', 'full_name'))
    for moment, (person, shift, seat), (code, equipment), before, present in changes:
        record = Period(code, equipment, shift, person, _employee_short_name(names.get(person)), moment, None, False)
        origin = replace(record, code=before[0], equipment=before[1]) if before and present else None
        if seat == 'partner':
            title = SECONDARY_LABELS[SECONDARY_SEATS[code]] + (' · в составе' if present else ' · снят')
        elif origin:
            title = 'Пересадка по данным расстановки'
        else:
            title = 'Внесён факт' if present else 'Факт снят'
        event = _event(day, moment, 'move' if seat == 'report' and origin else seat,
                       title, period=record, previous=origin)
        event['manual'] = True
        yield event


def _journal(day, periods, editions, reserve_events):
    start, _ = production_day_bounds(day)
    events = []
    last_person = {}
    last_machine = {}
    for period in periods:
        person_key = period.worked, period.shift, period.person_id
        machine_key = period.worked, period.shift, period.equipment.pk
        previous = last_person.get(person_key)
        replaced = last_machine.get(machine_key)
        if period.worked or period.start >= start:
            moved = (previous and previous.equipment.pk != period.equipment.pk
                     and previous.end and previous.end <= period.start)
            if moved:
                kind, title = ('move', 'Пересадка') if period.worked else ('reassigned', 'Смена назначения')
            elif period.worked and replaced and replaced.person_id != period.person_id:
                kind, title = 'replacement', 'Замена'
            else:
                kind, title = ('open', 'Смена открыта') if period.worked else ('assigned', 'Назначение')
            event = _event(day, period.start, kind, title, period=period, previous=previous if moved else None)
            if period.worked and replaced and replaced.person_id != period.person_id:
                event['replaced'] = replaced.name
            events.append(event)
        if period.end:
            kind, title = ('close', 'Смена закрыта') if period.worked else ('released', 'Назначение завершено')
            events.append(_event(day, period.end, kind, title, period=period))
        last_person[person_key] = last_machine[machine_key] = period
    for edition in editions:
        if edition.effective_at:
            if edition.handover:
                events.append(_event(day, edition.effective_at, 'handover', 'Смена вахты'))
            if edition.published:
                events.append(_event(day, edition.effective_at, 'published', 'Опубликована расстановка'))
    events.extend(_publication_events(day, editions))
    events.extend(reserve_events)
    # A release and a takeover may occur in the same transaction. Both refer to its final state.
    events.sort(key=lambda event: event['moment'])
    return events


class CrewActivity:
    """One day of work. Build once per request, including the times between publications."""

    def __init__(self, day, now, editions, *, reserve_events=()):
        self.day = day
        self.start, self.end = production_day_bounds(day)
        self.now = now
        self.editions = editions
        handovers = [e.effective_at for e in editions if e.handover]
        self.periods = sorted(_periods(day, now, handovers), key=lambda period: period.start)
        self.events = _journal(day, self.periods, editions, reserve_events)
        self.moves = sum(event['kind'] == 'move' for event in self.events)
        self.selected = None
        self.by_seat = defaultdict(list)
        self.locations = {}
        self.last_work_by_seat = {}
        self.last_work_by_person = {}

    def select(self, key):
        """For a link, show only the state immediately after that recorded instant."""
        edition = self.editions[0]
        if key:
            self.selected = next((event for event in self.events if event['key'] == key), None)
            if not self.selected:
                return None
            moment = self.selected['moment']
            approved = next((e for e in self.editions if not e.effective_at or e.effective_at <= moment), None)
            if not approved:
                approved = replace(edition, key='', label='', published=None, plans={}, fleet={}, watch='',
                                   effective_at=None, reported=frozenset())
            edition = replace(approved, cutoff=moment + timedelta(microseconds=1))
        else:
            moment = self.now
        for period in self.periods:
            if period.start > moment:
                continue
            self.locations[period.person_id, period.shift] = period.equipment.pk
            self.by_seat[period.equipment.pk, period.shift].append(period)
            if period.worked:
                self.last_work_by_seat[period.equipment.pk, period.shift] = period.start
                self.last_work_by_person[period.person_id, period.shift] = period.start
        return edition

    def add_machines(self, machines, cutoff):
        extra = {row.equipment.pk: row for rows in self.by_seat.values() for row in rows
                 if row.equipment.pk not in machines}
        if extra:
            repairs = _repair_states(extra.keys(), cutoff)
            for pk, row in extra.items():
                machines[pk] = (row.code, row.equipment, {}, repairs.get(pk, False))

    def _time_labels(self, period):
        detailed = bool(self.selected or (period.end and period.end - period.start < timedelta(minutes=1)))
        begin = _clock(max(period.start, self.start) if not period.worked else period.start,
                       self.day, seconds=detailed)
        # A standing assignment is clipped at the day boundary. That clock
        # time is not the start of a shift, even in the night column.
        started = begin if period.worked or period.start > self.start or (period.end and not self.selected) else ''
        if self.selected or not period.end:
            return started, f'с {begin}'
        return started, f'{begin} – {_clock(period.end, self.day, seconds=detailed)}'

    def decorate(self, seat, equipment, shift, ids, viewer_id):
        """The day view keeps every stint, including a return to the same machine."""
        primary_id, secondary_id = ids
        periods = self.by_seat.get((equipment.pk, shift), ())
        if self.selected:
            moment = self.selected['moment']
            active = [p for p in periods if not p.end or p.end > moment]
        else:
            active = periods
        worked = [p for p in active if p.worked]
        # An older standing appointment must not put someone back on a vacated truck.
        visible = worked or [
            p for p in active
            if (equipment.pk, shift) not in self.last_work_by_seat
            or self.last_work_by_seat[equipment.pk, shift] < p.start
        ]
        if not worked:
            visible = [p for p in visible if (p.person_id, shift) not in self.last_work_by_person
                       or self.last_work_by_person[p.person_id, shift] < p.start]
        if not visible:
            if periods or (primary_id, shift) in self.locations:
                seat.update(name='', secondary='', mine=False)
            elif (secondary_id, shift) in self.locations:
                seat.update(secondary='')
            return seat
        seat['periods'] = []
        for period in visible:
            partner = period.person_id == secondary_id
            started, interval = self._time_labels(period)
            seat['periods'].append({
                'name': period.name, 'mine': period.person_id == viewer_id,
                'role': seat['secondary_label'] if partner else '',
                'time': interval, 'started': started, 'worked': period.worked,
                'unfinished': period.worked and not period.end and not self.selected and self.now >= self.end,
            })
        if (secondary_id and all(p.person_id == secondary_id for p in visible)
                and self.locations.get((primary_id, shift), equipment.pk) == equipment.pk):
            seat['planned_primary'] = seat['name']
        seat['name'] = visible[-1].name
        if not any(p.person_id == primary_id for p in visible) or (secondary_id, shift) in self.locations:
            seat['secondary'] = ''
        return seat

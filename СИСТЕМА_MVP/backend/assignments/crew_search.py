"""Compact cross-category index for the deputy's placement search."""
from collections import defaultdict

from django.utils import timezone

from rotations.employee_watch_profile_changes import watch_profiles_on_date
from users.models import Employee, Role, TemporaryWorkTransfer
from users.newcomers import newcomer_labels
from users.work_profiles import active_specializations_for_positions, effective_specializations_by_employee_id

from .crew_categories import AUXILIARY_CATEGORIES, CATEGORY_LABELS, legacy_haul_profile
from .housing_crew import housing_roster_with_extensions
from .models import AssignmentStatus, CrewPlan, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment, OffEquipmentStatus, WorkShiftType
from .off_equipment import BLOCKING_STATUSES, booked_on_equipment_ids, off_equipment_on, off_equipment_workers
from .services import (WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES, crew_specialization_choices,
                       eligible_crew_employee_ids, production_work_date)


def _placement_roles():
    return set(Role.objects.filter(code__in=CATEGORY_LABELS, is_active=True).values_list('code', flat=True))


def _placement_locations(work_date, roles, *, current, include_drafts, housing=None):
    statuses = [CrewPlanStatus.PUBLISHED]
    if include_drafts:
        statuses.append(CrewPlanStatus.DRAFT)
    kinds = {**WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES, **{r: c.equipment_type for r, c in AUXILIARY_CATEGORIES.items()}}
    slots = CrewPlanSlot.objects.filter(
        plan__work_date=work_date, plan__role__code__in=roles,
        plan__status__in=statuses,
    )
    if housing:
        slots = CrewPlanSlot.objects.filter(plan__housing_preparation=housing, plan__role__code__in=roles)
    seats = {}
    reserved_roles = defaultdict(set)

    def former_truck(role, kind):
        return (role == 'driver' and 'crew_tractor' in roles
                and kind.casefold() == kinds['crew_tractor'].casefold())

    for role, status, equipment, number, kind, shift, primary, factual, secondary, active, kind_active in slots.order_by(
        'plan__revision'
    ).values_list('plan__role__code', 'plan__status', 'equipment_id', 'equipment__garage_number',
                  'equipment__equipment_type__name', 'shift_type', 'employee_id', 'reported_employee_id',
                  'secondary_employee_id', 'equipment__is_active', 'equipment__equipment_type__is_active'):
        if (current or include_drafts or housing) and active and kind_active and former_truck(role, kind):
            continue
        for person in (primary, factual, secondary):
            if person:
                reserved_roles[person].add(role)
        if current and (not active or not kind_active or kind.casefold() != kinds[role].casefold()):
            continue
        key = (role, equipment, shift)
        # A current draft (including an explicitly empty seat) takes precedence.
        if key not in seats or status == CrewPlanStatus.DRAFT:
            occupant = factual if current and status == CrewPlanStatus.PUBLISHED else primary or factual
            seats[key] = (number.removeprefix(kind + ' № '), occupant, secondary, status)

    if current:
        assignments = EquipmentAssignment.objects.within_watch().filter(
            role__code__in=roles, status=AssignmentStatus.ACCEPTED, ended_at__isnull=True,
            shift__isnull=True, shift_type__in=WorkShiftType.values,
        ).order_by('-assigned_at', '-pk')
        baseline = set()
        for role, equipment, number, kind, shift, person, active, kind_active in assignments.values_list(
            'role__code', 'equipment_id', 'equipment__garage_number', 'equipment__equipment_type__name',
            'shift_type', 'employee_id', 'equipment__is_active', 'equipment__equipment_type__is_active',
        ):
            if active and kind_active and former_truck(role, kind):
                # The driver can confirm the same vehicle in its new category.
                reserved_roles[person].add('crew_tractor')
                continue
            reserved_roles[person].add(role)
            key = (role, equipment, shift)
            if key in baseline or not active or not kind_active or kind.casefold() != kinds[role].casefold():
                continue
            baseline.add(key)
            # Before the first visit the live assignment supplies the draft's primary seat.
            previous = seats.get(key)
            if not previous or previous[3] != CrewPlanStatus.DRAFT:
                seats[key] = (number.removeprefix(kind + ' № '), person, previous[2] if previous else None, '')

    locations = defaultdict(list)
    for (role, equipment, shift), (number, primary, secondary, _) in seats.items():
        for position, person in [('primary', primary), ('secondary', secondary)]:
            if person:
                locations[person].append(dict(role=role, equipment=equipment, number=number,
                                              shift=shift, position=position))

    return locations, reserved_roles


def placement_shift_conflicts(work_date, changes):
    active = {row['employee_id']: row for row in changes if not row['pending']}
    if not active:
        return []
    roles = _placement_roles()
    draft, _ = _placement_locations(work_date, roles, current=True, include_drafts=True)
    published, _ = _placement_locations(work_date, roles, current=True, include_drafts=False)
    conflicts = []
    for employee_id, row in active.items():
        current_conflicts = [place for place in draft.get(employee_id, ()) if place['shift'] != row['shift_type']]
        unpublished = [
            place for place in published.get(employee_id, ())
            if place['shift'] != row['shift_type'] and place not in current_conflicts
        ]
        for places, needs_publish in ((current_conflicts, False), (unpublished, True)):
            for place in places:
                conflicts.append({
                    **row, **place, 'needs_publish': needs_publish, 'category': CATEGORY_LABELS[place['role']],
                })
    return conflicts


def free_candidate_roles(free, roles, *, allow_choices):
    # Keep regular eligibility separate from a position with several permitted specializations.
    eligible = defaultdict(set)
    if not free:
        return eligible, {}
    specs = effective_specializations_by_employee_id(free, infer_from_position=True)
    if 'excavator_operator' in roles:
        for person in eligible_crew_employee_ids('excavator_operator'):
            eligible[person].add('excavator_operator')
    if roles.intersection({'driver', 'crew_tractor'}):
        drivers = eligible_crew_employee_ids('driver')
        for worker in free:
            if worker.pk not in drivers:
                continue
            if 'driver' in roles:
                eligible[worker.pk].add('driver')
            if 'crew_tractor' in roles and legacy_haul_profile(worker, specs[worker.pk]):
                eligible[worker.pk].add('crew_tractor')
    for person, spec in specs.items():
        if spec and spec.is_active:
            if spec.code == 'assistant_excavator_operator' and 'excavator_operator' in roles:
                eligible[person].add('excavator_operator')
            eligible[person].update(role for role, category in AUXILIARY_CATEGORIES.items()
                                    if role in roles and category.accepts_profile(spec))

    options = {}
    if allow_choices:
        undecided = [worker for worker in free if not specs.get(worker.pk) and worker.personnel_position_id
                     and not eligible.get(worker.pk) and not worker.is_protected]
        if undecided:
            active_roles = list(Role.objects.filter(code__in=roles, is_active=True))
            positions = active_specializations_for_positions({w.personnel_position_id for w in undecided})
            pending = set(TemporaryWorkTransfer.objects.filter(
                status__in=[TemporaryWorkTransfer.Status.REQUESTED, TemporaryWorkTransfer.Status.APPROVED],
                effective_to__gte=timezone.localdate(), employee_id__in=[w.pk for w in undecided],
            ).values_list('employee_id', flat=True))
            for worker in undecided:
                if worker.pk not in pending:
                    options[worker.pk] = {role.code for role in active_roles
                                          if crew_specialization_choices(worker, role, positions)}
    return eligible, options


def _add_newcomer_details(people, options, entries, extensions):
    """Classify only the visible roster. A review flag never grants permission to assign."""
    labels = newcomer_labels(employee_ids=[person['id'] for person in people])
    newcomers = [person for person in people if labels.get(person['id'])]
    positions = {
        pk: name or legacy for pk, name, legacy in Employee.objects.filter(
            pk__in=[person['id'] for person in newcomers if not person['places']],
        ).values_list('pk', 'personnel_position__name', 'position')
    }
    for person in newcomers:
        pk = person['id']
        person['newcomer'] = labels[pk]
        if pk in extensions:
            person['extension_until'] = extensions[pk].extension_end.strftime('%d.%m.%Y')
        if person['places']:
            person['newcomer_group'] = 'assigned'
            continue

        person['position_label'] = positions.get(pk) or ''
        if pk in entries and entries[pk].status in BLOCKING_STATUSES:
            person['newcomer_group'] = 'other'
            person['assignment_blocked'] = True
        elif person['roles'] or options.get(pk):
            person['newcomer_group'] = 'waiting'
            if not person['roles']:
                person['needs_specialization'] = True
        else:
            person['newcomer_group'] = 'other'


def placement_people_index(work_date, *, visible_candidate, extension_lookup, housing=None):
    today = production_work_date()
    current = not housing and work_date == today
    if housing:
        work_date = housing.arrival_from
    roles = _placement_roles()
    future_roles = set()
    if not housing and work_date > today:
        future_roles = set(CrewPlan.objects.filter(
            work_date=work_date, status=CrewPlanStatus.DRAFT, housing_preparation__isnull=True,
        ).values_list('role__code', flat=True))
    locations, reserved_roles = _placement_locations(
        work_date, roles, current=current, include_drafts=current or bool(future_roles), housing=housing,
    )
    member_ids, _, extensions = housing_roster_with_extensions(housing) if housing else (None, set(), {})
    eligible = defaultdict(set)
    options = {}
    free = []
    off_equipment = {}
    entries = {}
    if current or housing or future_roles:
        if future_roles:
            roles = roles.intersection(future_roles)
        entries = {entry.employee_id: entry for entry in off_equipment_on(
            max(work_date, today), employee_ids=member_ids, include_reserve=current,
        )}
        unavailable_ids = set(locations) | {pk for pk, entry in entries.items() if entry.status in BLOCKING_STATUSES}
        workers = Employee.objects.filter(
            Employee.work_eligibility_q(max(work_date, today)), is_active=True, status=Employee.Status.ACTIVE,
        )
        if housing:
            workers = workers.filter(pk__in=member_ids)
        free = list(workers.exclude(pk__in=unavailable_ids).select_related('base_specialization'))
        # A plan can identify a driver who needs a specialization, but only the
        # current board offers the choice while assigning a machine.
        eligible, options = free_candidate_roles(free, roles, allow_choices=current or bool(housing))
        booked = set(locations) if housing else booked_on_equipment_ids(work_date, include_drafts=True)
        duty_workers = workers if housing else off_equipment_workers(work_date, entries)
        if current or housing:
            off_equipment = duty_workers.exclude(pk__in=booked - entries.keys()).only(
                'full_name', 'personnel_number', 'brigade_number', 'rotation',
            ).in_bulk()

    employees = {employee.pk: employee for employee in free}
    employees.update(Employee.objects.filter(pk__in=locations).only('full_name', 'personnel_number').in_bulk())
    employees.update(off_equipment)
    if not housing and employees:
        extensions = extension_lookup(work_date, employees.keys())
    profiles = watch_profiles_on_date(work_date, employees.keys())
    result = []
    for employee in employees.values():
        if (housing and employee.pk not in member_ids) or not visible_candidate(employee, extensions, profiles):
            continue
        places = locations.get(employee.pk, [])
        available = sorted(role for role in eligible[employee.pk]
                           if not (reserved_roles[employee.pk] - {role}))
        choices = sorted(options.get(employee.pk, ())) if current and not reserved_roles[employee.pk] else []
        duty = duty_shift = ''
        entry = None
        if not places and employee.pk in off_equipment and (employee.pk in entries or not (available or choices)):
            entry = entries.get(employee.pk)
            duty = entry.get_status_display() if entry else 'Требует уточнения'
            duty_shift = entry.shift_type if entry and entry.status in BLOCKING_STATUSES else ''
        if not (places or available or choices or duty):
            continue
        result.append(dict(id=employee.pk, full_name=employee.full_name, personnel_number=employee.personnel_number,
                           places=places, roles=available, choice_roles=choices, off_equipment=duty,
                           off_equipment_shift=duty_shift,
                           is_reserve=bool(entry and entry.status == OffEquipmentStatus.RESERVE)))
    _add_newcomer_details(result, options, entries, extensions)
    return result

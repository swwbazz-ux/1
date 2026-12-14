"""Read the same shifts as the clerk map. Never expose neighbouring residents."""
from collections import defaultdict

from django.utils import timezone

from .housing_preparation import filter_plan_residents, planned_work
from references.models import Dormitory
from .models import PhysicalBed
from .watch_templates import _block_conflicts


def preparation_work(board):
    from assignments.housing_crew import housing_crew_assignment_labels
    filter_plan_residents(board)
    assignments = housing_crew_assignment_labels([board.pk])
    people = {pk: planned_work(slots) for (_, pk), slots in assignments.items()}
    for seat in board.beds.values():
        if seat.get('employee') and seat['employee'] not in people:
            people[seat['employee']] = planned_work((), seat['shift'])
    return people


def housing_conflicts(board, date, deputy, scope):
    from assignments.deputy_scope import ALL_BRIGADES, _deputy_extensions, _in_deputy_roster
    from rotations.employee_watch_profile_changes import watch_profiles_on_date
    from users.deputy_seats import seat_holder, seat_scope
    from users.models import Employee

    rooms = defaultdict(list)
    occupants = {}
    if board:
        date = board.arrival_from
        deputy = seat_holder(board.incoming_watch_seat)
        scope = seat_scope(board.incoming_watch_seat)
        work = preparation_work(board)
        beds = PhysicalBed.objects.filter(
            stable_id__in=board.beds, room__dormitory__number__in=('5', '6'),
            room__dormitory__kind=Dormitory.Kind.OWN,
        ).select_related('room__dormitory')
        for bed in beds:
            pk = board.beds[bed.stable_id]['employee']
            occupants[bed.pk] = pk
            bed.active_occupancy = True
            bed.shift_label = (work[pk] if pk else planned_work((), board.beds[bed.stable_id]['shift']))['shift_label']
            rooms[bed.room].append(bed)
    else:
        from .views import _clerk_map_rooms, _clerk_map_occupancies, _housing_work_by_resident
        now = timezone.now()
        current = list(_clerk_map_rooms(now))
        stays = _clerk_map_occupancies(current)
        profiles = _housing_work_by_resident([item.resident for item in stays], stays, now)
        for room in current:
            for bed in room.beds.all():
                if not bed.active_occupancies:
                    continue
                stay = bed.active_occupancies[0]
                occupants[bed.pk] = stay.resident.employee_id
                bed.active_occupancy = stay
                bed.shift_label = profiles[stay.resident_id]['shift_label']
                rooms[room].append(bed)

    # Count everyone in a block, including external residents. Filter names only afterwards.
    issues = []
    for room, beds in rooms.items():
        messages = _block_conflicts(beds)
        for bed in beds:
            if bed.pk in messages and occupants[bed.pk]:
                issues.append((occupants[bed.pk], room, messages[bed.pk]))
    if not issues:
        return []
    ids = {pk for pk, _, _ in issues}
    people = Employee.objects.only('full_name').in_bulk(ids)
    profiles = watch_profiles_on_date(date, ids)
    extensions = _deputy_extensions(deputy, date, employee_ids=ids) if scope != ALL_BRIGADES else {}
    result = defaultdict(list)
    for pk, room, message in issues:
        if pk in people and _in_deputy_roster(people[pk], scope, extensions, profiles):
            result[f'КИС-{room.dormitory.number} · комната {room.number} · {message}'].append(people[pk].full_name)
    return [dict(location=key, employees=sorted(names)) for key, names in sorted(result.items())]

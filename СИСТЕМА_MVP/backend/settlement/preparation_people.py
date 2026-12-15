"""Read-only personnel suggestions for a housing preparation on its arrival date."""
from django.db.models import Exists, OuterRef, Q

from rotations.employee_watch_profile_changes import applied_watch_profile_changes_on, watch_profiles_on_date
from users.excavator_machine_access import personnel_only
from users.models import Employee, EmployeeAccess
from users.schedule_watches import WATCH_LABELS
from users.watch_rules import watch_rules_on

from .personnel_categories import resident_profile_labels


# These are reversible housing decisions, independent of the deputy's attendance list.
WATCH_GROUPS = {
    'defer': 'Заезд не подтверждён',
    'sick': 'Больничный',
    'study': 'Учебный отпуск',
    'later': 'Заедет позже',
}
PREPARATION_EXCLUDED_MESSAGE = 'В списке заезда отмечено «Не заезжает». Чтобы включить сотрудника, восстановите строку.'


def _identified_ids(rows):
    ids = set()
    for row in rows:
        person = row.get('employee')
        if not person or not person.get('id'):
            continue
        verified = row.get('verify_identity')
        exact_number = row.get('excel_number') and row['excel_number'] == person.get('number')
        if verified is False or (verified is None and exact_number):
            ids.add(person['id'])
    return ids


def verified_arrival_ids(queue):
    """Only identified employees can be moved between the live housing lists."""
    return _identified_ids(queue.get('rows', ())) | _identified_ids(queue.get('held', ()))


def preparation_excluded_people(queue):
    """IDs positively identified in arrival rows marked «Не заезжает»."""
    return _identified_ids(row for row in queue.get('excluded', ()) if not row.get('deputy_declined')) if queue else set()


def excluded_arrival_ids(arrivals):
    """Same verified Excel exclusions without building all placement suggestions for a lookup."""
    if not arrivals or not arrivals.review.get('guided'):
        return set()
    keys = set(arrivals.review.get('excluded_keys', ()))
    return _identified_ids(row for row in arrivals.review['rows'] if row['key'] in keys)


def _personnel(board):
    return personnel_only(Employee.objects.filter(
        is_active=True, status=Employee.Status.ACTIVE,
    )).filter(
        Q(hired_at__isnull=True) | Q(hired_at__lte=board.arrival_from),
        Q(dismissed_at__isnull=True) | Q(dismissed_at__gte=board.arrival_from),
    )


def _admin_only():
    accesses = EmployeeAccess.objects.filter(employee_id=OuterRef('pk'))
    other_roles = accesses.exclude(role__code='admin').filter(is_active=True, role__is_active=True).exclude(
        status=EmployeeAccess.Status.DEACTIVATED,
    )
    # A worker's application access can legitimately consist of the admin role alone.
    return (Q(personnel_position_id__isnull=True, position='') & Exists(accesses.filter(role__code='admin'))
            & ~Exists(other_roles))


def _classify(board, people, rules):
    profiles = watch_profiles_on_date(board.arrival_from, people, rules=rules)
    result = {}
    for pk, profile in profiles.items():
        code, name, brigade = profile.schedule_code, profile.schedule_name, profile.brigade_number
        if code and profile.brigade_code:
            brigade = int(profile.brigade_code)
        watch = profile.watch_seat
        result[pk] = {
            'schedule': name, 'brigade': brigade, 'watch_label': WATCH_LABELS.get(watch, ''),
            'watch_matches': board.incoming_watch_seat == watch if board.incoming_watch_seat and watch else None,
        }
    return result


def preparation_employee_profiles(board, employee_ids):
    if board is None:
        return {}
    people = list(_personnel(board).filter(pk__in=employee_ids).values_list('pk', flat=True))
    return _classify(board, people, watch_rules_on(board.arrival_from)) if people else {}


def preparation_watch_people(board, queue=None):
    if board is None or board.incoming_watch_seat not in WATCH_LABELS:
        return []
    if queue is None:
        from .preparation_import import preparation_queue
        queue = preparation_queue(board)
    occupied = {seat['employee'] for seat in board.beds.values() if seat.get('employee')}
    occupied.update(int(pk) for pk, decision in board.arrival_decisions.items() if decision['coming'] is False)
    if queue:
        occupied.update(_identified_ids(queue.get('rows', ())))
        occupied.update(_identified_ids(queue.get('held', ())))
        occupied.update(preparation_excluded_people(queue))

    baseline = Q(work_schedule__isnull=True) & ~Q(rotation='')
    rules = watch_rules_on(board.arrival_from)
    changed = Q(pk__in=[])
    for code, mapping in rules.items():
        numbers = [number for number, seat in mapping.items() if seat == board.incoming_watch_seat]
        if not numbers:
            continue
        card = Q(work_schedule__code=code)
        decision = Q(new_work_schedule__code=code)
        if 0 not in numbers:
            card &= Q(brigade_number__in=numbers)
            decision &= Q(new_brigade_number__in=numbers)
        baseline |= card
        changed |= decision
    decisions = applied_watch_profile_changes_on(board.arrival_from).filter(changed)
    people = {
        row.pk: row for row in _personnel(board).exclude(_admin_only()).exclude(pk__in=occupied)
        .filter(baseline | Q(pk__in=decisions.values('employee_id')))
        .select_related('personnel_position').only(
            'full_name', 'personnel_number', 'position', 'personnel_position__name',
            'personnel_position__settlement_category',
        ).order_by('full_name', 'pk')
    }
    profiles = _classify(board, people, rules)
    from assignments.housing_crew import housing_crew_assignment_labels
    from .housing_preparation import planned_work
    assignments = housing_crew_assignment_labels([board.pk])
    return [
        {'id': pk, 'name': row.full_name, 'number': row.personnel_number or '',
         **resident_profile_labels(row), **profiles[pk],
         'confirmed': board.arrival_decisions.get(str(pk), {}).get('coming', False),
         **planned_work(assignments.get((board.pk, pk), ()))}
        for pk, row in people.items() if pk in profiles and profiles[pk]['watch_matches'] is True
    ]

"""Read-only personnel suggestions for a housing preparation on its arrival date."""
import re

from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Trim

from assignments.deputy_views import ALL_BRIGADES, _deputy_brigades
from rotations.employee_watch_profile_changes import applied_watch_profile_changes_on, watch_profiles_on_date
from users.excavator_machine_access import personnel_only
from users.models import Employee, EmployeeAccess, WorkSchedule
from users.schedule_watches import SCHEDULE_DESIGNATIONS, WATCH_BY_BRIGADE, deputy_brigade_numbers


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


def preparation_excluded_people(queue):
    """IDs positively identified in arrival rows marked «Не заезжает»."""
    return _identified_ids(queue.get('excluded', ())) if queue else set()


def _board_scope(board):
    deputy = board.incoming_deputy
    scope = _deputy_brigades(deputy)
    if scope == ALL_BRIGADES or not deputy.is_active or deputy.status != Employee.Status.ACTIVE:
        return None
    number = (deputy.personnel_number or '').strip()
    if not number or Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE).exclude(pk=deputy.pk).alias(
        clean_number=Trim('personnel_number'),
    ).filter(clean_number=number).exists():
        return None
    return scope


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


def _schedule_key(text):
    return re.sub(r'\s*([№/])\s*', r'\1', ' '.join(text.casefold().split()))


def _legacy_schedule_names():
    names = {code: title for code, title in SCHEDULE_DESIGNATIONS.items()}
    names.update(WorkSchedule.objects.filter(code__in=names).values_list('code', 'name'))
    lookup = {}
    for code, name in names.items():
        for label in (name, SCHEDULE_DESIGNATIONS[code], SCHEDULE_DESIGNATIONS[code].removeprefix('График ')):
            key = _schedule_key(label)
            if key in lookup and lookup[key] != code:
                lookup[key] = None
            else:
                lookup[key] = code
    return lookup, names


_LEGACY_PROFILE = re.compile(r'(.+?)[\s,;]+(?:бригада|бр\.?|б)\s*№?\s*([1-4])\s*\.?', re.I)


# 1C exports predate the separate /1 schedule entries. Only accept the known shift
# and crew counts for each number, with ordinary duration or changeover annotations.
_LEGACY_LONG_NAME = re.compile(
    r'график(?: сменности)?№(11|12)(/1)?\s*\(([12])(?:-?х)?\s+сменный,\s*([24])(?:-?х)?\s+бригадный\)'
    r'(?:\s*\((?:перевахтовка|(?:вахта\s+)?\d+\s+дней(?:,\s*\d+\s+ночей)?)\))*',
)


def _legacy_schedule_code(title, catalogue):
    key = _schedule_key(title)
    match = _LEGACY_LONG_NAME.fullmatch(key)
    if not match:
        return catalogue.get(key)
    if (match[3], match[4]) != {'11': ('1', '2'), '12': ('2', '4')}[match[1]]:
        return None
    code = f'schedule_{match[1]}' + ('_1_2026' if match[2] else '')
    return code if catalogue.get(key, code) == code else None


def _classify(board, people, scope):
    profiles = watch_profiles_on_date(board.arrival_from, people)
    legacy = {pk for pk, profile in profiles.items()
              if profile.work_schedule_id is None and profile.brigade_number is None and people[pk]['rotation']}
    if legacy:
        # A dated decision which cleared the structured profile supersedes the old free text as well.
        legacy.difference_update(applied_watch_profile_changes_on(board.arrival_from).filter(
            employee_id__in=legacy,
        ).values_list('employee_id', flat=True))
    if legacy:
        legacy_names, labels = _legacy_schedule_names()
    result = {}
    for pk, profile in profiles.items():
        code, name, brigade = profile.schedule_code, profile.schedule_name, profile.brigade_number
        if pk in legacy and (match := _LEGACY_PROFILE.fullmatch(people[pk]['rotation'].strip())):
            code = _legacy_schedule_code(match[1], legacy_names)
            if code:
                name, brigade = labels[code], int(match[2])
        watch = WATCH_BY_BRIGADE.get(code, {}).get(brigade, '')
        result[pk] = {
            'schedule': name, 'brigade': brigade, 'watch_label': watch,
            'watch_matches': str(brigade) in deputy_brigade_numbers(scope, code) if scope and watch else None,
        }
    return result


def preparation_employee_profiles(board, employee_ids):
    if board is None:
        return {}
    people = {row['pk']: row for row in _personnel(board).filter(pk__in=employee_ids).values('pk', 'rotation')}
    return _classify(board, people, _board_scope(board)) if people else {}


def preparation_watch_people(board, queue=None):
    if board is None or not (scope := _board_scope(board)):
        return []
    if queue is None:
        from .preparation_import import preparation_queue
        queue = preparation_queue(board)
    occupied = {seat['employee'] for seat in board.beds.values()}
    if queue:
        occupied.update(_identified_ids(queue.get('rows', ())))
        occupied.update(preparation_excluded_people(queue))

    baseline = Q(work_schedule__isnull=True, brigade_number__isnull=True) & ~Q(rotation='')
    changed = Q()
    for code in WATCH_BY_BRIGADE:
        numbers = deputy_brigade_numbers(scope, code)
        baseline |= Q(work_schedule__code=code, brigade_number__in=numbers)
        changed |= Q(new_work_schedule__code=code, new_brigade_number__in=numbers)
    decisions = applied_watch_profile_changes_on(board.arrival_from).filter(changed)
    people = {
        row['pk']: row for row in _personnel(board).exclude(_admin_only()).exclude(pk__in=occupied)
        .filter(baseline | Q(pk__in=decisions.values('employee_id')))
        .order_by('full_name', 'pk').values('pk', 'full_name', 'personnel_number', 'rotation')
    }
    profiles = _classify(board, people, scope)
    return [
        {'id': pk, 'name': row['full_name'], 'number': row['personnel_number'] or '', **profiles[pk]}
        for pk, row in people.items() if pk in profiles and profiles[pk]['watch_matches'] is True
    ]

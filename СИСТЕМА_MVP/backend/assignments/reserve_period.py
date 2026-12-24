"""Период резерва. Снимок хранится вместе с уже существующим событием публикации."""
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.production_time import production_work_date
from rotations.employee_watch_profile_changes import watch_profiles_on_date
from settlement.models import EmployeeBedOccupancy
from shifts.models import WatchPeriod
from users.deputy_seats import seat_holder, seat_scope
from users.excavator_machine_access import personnel_only
from users.models import AdminActionLog, Employee
from users.schedule_watches import belongs_to_deputy_watch

from .models import OffEquipmentStatus


def current_watch():
    # crew_permissions imports the publication service.
    from .crew_permissions import PlacementWatches
    return PlacementWatches.load()


def watch_key(watch):
    """The actual handover, not the next housing draft or the name of the deputy."""
    from .crew_watch_swap import SWAP_ACTION
    receipt = watch.receipt
    if not receipt:
        receipt = AdminActionLog.objects.filter(
            action_code=SWAP_ACTION, object_type='HousingPreparation',
        ).order_by('-pk').only('pk').first()
    return f'{watch.current_seat}:{receipt.pk if receipt else 0}'


def current_map(watch):
    return watch.active if watch.active and not watch.awaiting_swap else None


def watch_extensions(watch, day, *, employee_ids=None):
    from .deputy_scope import _deputy_extensions
    deputy = seat_holder(watch.current_seat)
    if not deputy:
        return {}
    return _deputy_extensions(deputy, day, employee_ids=employee_ids, include_clerk=True)


def watch_people(watch, day, *, employee_ids=None, extensions=None, existing=()):
    """Все профессии реального состава. Без фильтра по правам на приложение."""
    if not watch.current_seat:
        return []
    if extensions is None:
        extensions = watch_extensions(watch, day, employee_ids=employee_ids)
    people = personnel_only(Employee.objects.filter(
        Employee.work_eligibility_q(day), is_active=True, status=Employee.Status.ACTIVE, is_protected=False,
    ))
    if employee_ids is not None:
        people = people.filter(pk__in=employee_ids)
    board = current_map(watch)
    if board:
        declined = {int(pk) for pk, decision in board.arrival_decisions.items() if not decision['coming']}
        people = people.exclude(pk__in=declined)
    if board and (employee_ids is None or not set(employee_ids).issubset(existing)):
        from settlement.services import effective_occupancy_at_q, unsettled_current_roster_employees
        from .housing_crew import housing_roster
        _, arrived = housing_roster(board)
        now = timezone.now()
        arrived.update(EmployeeBedOccupancy.objects.filter(
            effective_occupancy_at_q(now),
        ).values_list('resident__employee_id', flat=True))
        arrived.update(unsettled_current_roster_employees(now).values_list('pk', flat=True))
        people = people.filter(pk__in=arrived | set(extensions) | set(existing))
    people = list(people.select_related('personnel_position', 'base_specialization').order_by('full_name', 'pk'))
    profiles = watch_profiles_on_date(day, [person.pk for person in people])
    scope = seat_scope(watch.current_seat)
    return [person for person in people if person.pk in extensions
            or belongs_to_deputy_watch(profiles.get(person.pk), scope)]


def reserve_snapshot(employee, day):
    """Запоминаем границу один раз. Новая вахта с тем же руководителем имеет другой ключ."""
    from settlement.watch_arrival_transfer import personal_watch_end
    watch = current_watch()
    extensions = watch_extensions(watch, day, employee_ids=[employee.pk])
    if not watch_people(watch, day, employee_ids=[employee.pk], extensions=extensions):
        raise ValidationError('Сотрудник не входит в подтверждённый состав действующей вахты.')
    until = None
    extension = extensions.get(employee.pk)
    if extension:
        until = extension.extension_end
    else:
        profile = watch_profiles_on_date(day, [employee.pk]).get(employee.pk)
        if profile and profile.watch_composition_id:
            periods = list(WatchPeriod.objects.filter(
                watch_composition_id=profile.watch_composition_id, is_active=True,
                starts_on__lte=day, ends_on__gte=day,
            )[:2])
            if len(periods) > 1:
                raise ValidationError('Для сотрудника найдены две действующие вахты. Проверьте даты.')
            if periods:
                period = periods[0]
                until = personal_watch_end(
                    period=period, employee=employee, work_date=day, missing_ok=True,
                ) or period.ends_on
    # When a dated roster is absent the next actual handover is the boundary.
    return {'watch': watch_key(watch), 'until': until.isoformat() if until else '',
            'employee': employee.pk, 'extension': bool(extension)}


def reserve_ids_on(latest, day):
    """Legacy rows without a receipt remain daily. A new status always supersedes the older one."""
    rows = {str(pk): (person, start, updated.isoformat()) for pk, person, start, updated in
            latest.filter(status=OffEquipmentStatus.RESERVE).values_list('pk', 'employee_id', 'work_date', 'updated_at')}
    if not rows:
        return set()
    events = AdminActionLog.objects.filter(
        action_code='crew_off_equipment_published', object_type='CrewOffEquipment', object_id__in=rows,
    ).order_by('-pk').values_list('object_id', 'undo_payload')
    valid = set()
    today = production_work_date()
    watch = None
    extending = {}
    for key, payload in events:
        if key not in rows:
            continue
        person, start, updated = rows.pop(key)
        stamp = payload.get('reserve')
        if not stamp or stamp.get('version') != updated or stamp.get('employee') != person:
            if start == day:
                valid.add(int(key))
            continue
        if stamp['until'] and stamp['until'] < day.isoformat():
            continue
        if watch is None:
            watch = current_watch()
            epoch = watch_key(watch)
        if day >= today and stamp['watch'] != epoch:
            continue
        if stamp['extension'] and day == today:
            extending[person] = int(key)
        else:
            valid.add(int(key))
    if extending:
        extensions = watch_extensions(watch, day, employee_ids=extending.keys())
        valid.update(extended for person, extended in extending.items() if person in extensions)
    valid.update(int(key) for key, (_, start, _) in rows.items() if start == day)
    return valid

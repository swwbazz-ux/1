"""Резерв действующей вахты. Чтение состава и подбор не создают черновики."""
import json
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.urls import reverse
from django.utils.crypto import salted_hmac

from core.production_time import production_work_date
from references.models import Equipment
from shifts.models import EmployeeShift
from shifts.watch_shift_changes import watch_shifts_on
from users.deputy_seats import seat_holder
from users.models import Employee, Role
from users.schedule_watches import WATCH_LABELS

from .crew_categories import CATEGORY_LABELS
from .crew_search import free_candidate_roles
from .housing_crew import housing_crew_url
from .models import CrewOffEquipment, CrewPlan, CrewPlanSlot, CrewPlanStatus, OffEquipmentStatus
from .off_equipment import booked_on_equipment_ids, off_equipment_on, publish_off_equipment
from .reserve_period import watch_extensions, watch_key, watch_people
from .services import crew_export_slots, eligible_crew_employee_ids, validate_employee_equipment_organization


def _profession(person):
    value = person.personnel_position.name if person.personnel_position_id else person.position
    return (value or '').strip() or 'Должность не указана'


def _order(row):
    return (row['profession'].casefold().replace('ё', 'е'),
            row['name'].casefold().replace('ё', 'е'), row['id'])


def _version(*items):
    return salted_hmac('assignments.reserve', json.dumps(items, sort_keys=True)).hexdigest()


def _open_shifts():
    return set(EmployeeShift.objects.filter(closed_at__isnull=True).values_list('employee_id', flat=True))


def visible_reserve_ids(watch, day, ids, *, available_only=False):
    if not ids:
        return set()
    free = set(ids) - booked_on_equipment_ids(day, include_drafts=available_only) - _open_shifts()
    return {p.pk for p in watch_people(watch, day, employee_ids=free, existing=free)} if free else set()


def available_reserve_ids(day, candidate_ids):
    from .reserve_period import current_watch
    ids = set(off_equipment_on(day, employee_ids=candidate_ids).filter(
        status=OffEquipmentStatus.RESERVE,
    ).values_list('employee_id', flat=True))
    return visible_reserve_ids(current_watch(), day, ids, available_only=True) if ids else set()


def validate_replacement(plan, slot, employee, replacement, *, position, manual_override):
    outgoing, day = replacement
    if (not employee or position != 'primary' or manual_override or plan.housing_preparation_id
            or day != plan.work_date.isoformat() or plan.work_date != production_work_date()
            or slot.employee_id != outgoing or slot.reported_employee_id):
        raise _stale()
    list(Employee.objects.select_for_update().filter(pk__in=[employee.pk, outgoing]).order_by('pk'))
    if outgoing in _open_shifts():
        raise ValidationError('У сменяемого сотрудника ещё открыта смена.')
    if employee.pk not in available_reserve_ids(plan.work_date, [employee.pk]):
        raise _stale()


def _projected_seats(day):
    """Include carried trainees and reported operators even on unopened tabs."""
    drafts = {plan.role_id: plan for plan in CrewPlan.objects.filter(
        work_date=day, status=CrewPlanStatus.DRAFT, housing_preparation__isnull=True,
    ).select_related('role').prefetch_related('slots')}
    for role in Role.objects.filter(is_active=True, code__in=CATEGORY_LABELS).order_by('code'):
        draft = drafts.get(role.pk)
        plan = draft or CrewPlan(work_date=day, role=role)
        for slot in crew_export_slots(plan, list(draft.slots.all()) if draft else []):
            if slot.employee_id or slot.secondary_employee_id or slot.reported_employee_id:
                yield role.code, slot


def _occupants(seats):
    return {pk for _, seat in seats
            for pk in (seat.employee_id, seat.secondary_employee_id, seat.reported_employee_id) if pk}


def validate_carried_seats(day, person_id):
    # A previous-day trainee or factual driver need not have an EquipmentAssignment.
    if CrewPlanSlot.objects.filter(plan__work_date__lt=day).filter(
        Q(secondary_employee_id=person_id) | Q(reported_employee_id=person_id)
        | Q(baseline_reported_employee_id=person_id),
    ).exists() and person_id in _occupants(_projected_seats(day)):
        raise ValidationError('Сотрудник уже в экипаже. Сначала снимите его с техники.')


def _export_person(row):
    return {'employee_id': row['id'], 'full_name': row['name'], 'profession': row['profession']}


def reserve_export_rows(*, work_date, watch, exclude_ids=()):
    """Общая выгрузка. Только действующая вахта, без повторов с экипажами."""
    if work_date != production_work_date() or not watch.current_seat:
        return []
    ids = set(off_equipment_on(work_date).filter(
        status=OffEquipmentStatus.RESERVE,
    ).values_list('employee_id', flat=True)) - set(exclude_ids)
    if not ids:
        return []
    ids -= booked_on_equipment_ids(work_date) | _open_shifts()
    return [{'employee_id': person.pk, 'full_name': person.full_name, 'profession': _profession(person)}
            for person in watch_people(watch, work_date, employee_ids=ids, existing=ids)]


def _replacements(day, employees, entries, seats, reserves, unavailable, open_ids):
    """Preselect legal candidates. The normal locked slot update still checks every constraint."""
    if not reserves:
        return []
    results = []
    machine_ids = {seat.equipment_id for _, seat in seats if seat.employee_id}
    machines = Equipment.objects.select_related('equipment_type').in_bulk(machine_ids)
    roles = {role for role, seat in seats if seat.employee_id}
    # The general search includes assistants. For replacing an operator only the primary role is valid.
    eligible, _ = free_candidate_roles(reserves, roles - {'excavator_operator'}, allow_choices=False)
    if 'excavator_operator' in roles:
        for pk in eligible_crew_employee_ids('excavator_operator'):
            eligible[pk].add('excavator_operator')
    for role, seat in seats:
        person = employees.get(seat.employee_id)
        machine = machines.get(seat.equipment_id)
        if not person or not machine or person.pk in open_ids or seat.reported_employee_id:
            continue
        candidates = []
        for candidate in reserves:
            if role not in eligible[candidate.pk]:
                continue
            try:
                validate_employee_equipment_organization(candidate, machine)
            except ValidationError:
                continue
            candidates.append(candidate.pk)
        replacements = urlencode(dict(replace_equipment=machine.pk, replace_shift=seat.shift_type,
                                       replace_person=person.pk, replace_date=day.isoformat()))
        results.append(dict(
            id=f'machine-{machine.pk}-{seat.shift_type}', name=person.full_name, profession=_profession(person),
            shift=seat.shift_type, label=f'{machine.equipment_type.name} {machine.garage_number}',
            url=f'{housing_crew_url(role)}&{replacements}', candidates=candidates,
        ))

    other_work = [item for pk, item in entries.items() if pk in employees and pk not in unavailable
                  and item.status == OffEquipmentStatus.OTHER_WORK and item.location]
    shifts = watch_shifts_on(day, employee_ids=[item.employee_id for item in other_work]) if other_work else {}
    for entry in other_work:
        person = employees[entry.employee_id]
        change = shifts.get(person.pk)
        shift = change.shift_type if change else entry.shift_type
        if not shift:
            continue
        profession = _profession(person)
        candidates = [candidate.pk for candidate in reserves
                      if profession != 'Должность не указана' and _profession(candidate).casefold() == profession.casefold()]
        results.append(dict(id=f'work-{entry.pk}', name=person.full_name, profession=profession,
                            shift=shift, label=entry.location, url='', candidates=candidates))
    return sorted(results, key=lambda row: (row['name'].casefold(), row['id']))


def reserve_board(watch, day, access, *, entries=None, seats=None, for_export=False):
    if entries is None:
        entries = {item.employee_id: item for item in off_equipment_on(day)}
    extensions = watch_extensions(watch, day)
    employees = {worker.pk: worker for worker in watch_people(
        watch, day, extensions=extensions, existing=entries,
    )}
    if seats is None:
        seats = list(_projected_seats(day))
    open_ids = _open_shifts()
    busy = booked_on_equipment_ids(day) | open_ids
    unavailable = busy | booked_on_equipment_ids(day, include_drafts=True) | _occupants(seats)
    people, reserves = [], []
    for pk, worker in employees.items():
        entry = entries.get(pk)
        reserved = bool(entry and entry.status == OffEquipmentStatus.RESERVE)
        if pk in busy or (not reserved and (entry or pk in unavailable)):
            continue
        extension = extensions.get(pk)
        people.append(dict(
            id=pk, name=worker.full_name, profession=_profession(worker), reserved=reserved,
            version=entry.updated_at.isoformat() if entry else '', pending=pk in unavailable,
            extension=extension.extension_end.strftime('На продлении до %d.%m.%Y') if extension else '',
        ))
        if reserved and pk not in unavailable:
            reserves.append(worker)
    people.sort(key=_order)
    options = [] if for_export else _replacements(day, employees, entries, seats, reserves, unavailable, open_ids)
    name = watch.current_name
    if not name:
        leader = seat_holder(watch.current_seat)
        name = WATCH_LABELS.get(watch.current_seat, 'Действующая вахта')
        if leader and leader.full_name.strip():
            name += ' · ' + leader.full_name.split()[0]
    epoch = watch_key(watch)
    version = _version(access.pk, day.isoformat(), epoch, name, [row for row in people if row['reserved']])
    duty_versions = sorted((item.pk, item.updated_at.isoformat()) for item in entries.values()
                           if item.employee_id in employees and item.status == OffEquipmentStatus.OTHER_WORK)
    token = _version(version, people, options, duty_versions)
    base = reverse('deputy_off_equipment') + f'?status=reserve&version={version}&format='
    return dict(watch_name=name, people=people, editable=watch.can_edit_current(access.employee),
                token=token, access_id=access.pk, version=version, replacements=options,
                excel_url=base + 'xlsx', max_url=base + 'image')


def export_board(board, day, fmt, version):
    from .reserve_exports import reserve_export_response
    if version != board['version']:
        return HttpResponse('Список резерва изменился. Откройте его заново.', status=409)
    return reserve_export_response(
        fmt=fmt, access_id=board['access_id'], work_date=day, watch_name=board['watch_name'],
        rows=[_export_person(row) for row in board['people'] if row['reserved']], version=board['version'],
    )


def _stale():
    return ValidationError('Список изменился. Обновите его и повторите действие.')


@transaction.atomic
def change_reserve(*, watch, day, access, data):
    """The deputy seat, active watch and watch rules are locked by the calling view."""
    try:
        employee_id = int(data['employee_id'])
    except (KeyError, ValueError, TypeError):
        raise _stale()
    if data.get('work_date') != day.isoformat() or not 0 < employee_id < 2**63:
        raise _stale()
    # Lock both people in a fixed order before rechecking the current list.
    replacement = data.get('replacement_id')
    lock_ids = {employee_id}
    source = None
    if replacement:
        if (not replacement.startswith('work-') or len(replacement) > 23
                or not replacement[5:].isascii() or not replacement[5:].isdigit()):
            raise _stale()
        source = CrewOffEquipment.objects.filter(
            pk=int(replacement[5:]), work_date=day, status=OffEquipmentStatus.OTHER_WORK,
        ).first()
        if not source:
            raise _stale()
        lock_ids.add(source.employee_id)
    list(Employee.objects.select_for_update().filter(pk__in=lock_ids).order_by('pk'))
    seats = list(_projected_seats(day))
    board = reserve_board(watch, day, access, seats=seats)
    person = next((p for p in board['people'] if p['id'] == employee_id), None)
    if (not board['editable'] or data.get('reserve_token') != board['token'] or not person
            or person['pending'] or person['version'] != data.get('expected_version', '')):
        raise _stale()
    status = data.get('status')
    shift = location = ''
    # Only an explicit confirmed substitution copies the work and shift.
    if source:
        target = next((r for r in board['replacements'] if r['id'] == replacement), None)
        if status != OffEquipmentStatus.OTHER_WORK or not target or employee_id not in target['candidates']:
            raise _stale()
        shift, location = target['shift'], target['label']
        publish_off_equipment(
            employee_id=source.employee_id, work_date=day, actor=access.employee, status=OffEquipmentStatus.CLEARED,
            shift_type='', location='', expected_version=source.updated_at.isoformat(), validate_employee=lambda _: None,
        )
    elif status != (OffEquipmentStatus.CLEARED if person['reserved'] else OffEquipmentStatus.RESERVE):
        raise _stale()
    publish_off_equipment(
        employee_id=employee_id, work_date=day, actor=access.employee, status=status,
        expected_version=person['version'], shift_type=shift, location=location, validate_employee=lambda _: None,
    )
    # This operation cannot change the fleet. Reuse its read-only projection in the response.
    return seats

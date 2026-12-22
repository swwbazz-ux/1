"""Copy last watch's Excel assignments into a housing preparation draft."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import chain
import json

from django.core import signing
from django.core.exceptions import ValidationError

from references.models import Equipment
from users.models import Employee, Role

from .crew_categories import CATEGORY_LABELS, SECONDARY_LABELS, SECONDARY_SEATS, crew_equipment_number
from .crew_excel_import import (
    TRANSITION, _crew_values, _employee_matches, _name_parts, _number,
)
from .housing_crew import open_housing_crew
from .models import CrewPlan, CrewPlanSlot, CrewPlanStatus, WorkShiftType
from .off_equipment import blocked_off_equipment_ids
from .services import (
    CREW_SLOT_POSITION_PRIMARY, CREW_SLOT_POSITION_SECONDARY, _validate_crew_employee,
    eligible_crew_employee_ids, equipment_queryset_for_work_role, production_work_date,
    update_crew_draft_slot, validate_employee_equipment_organization,
)

CONFIRMATION_SALT = 'deputy-housing-crew-excel'
POSITIONS = (CREW_SLOT_POSITION_PRIMARY, CREW_SLOT_POSITION_SECONDARY)


@dataclass(frozen=True)
class DraftSeat:
    role: Role
    equipment: Equipment
    shift: str
    position: str
    employee: Employee
    address: str

    @property
    def key(self):
        return self.role.pk, self.equipment.pk, self.shift, self.position

    @property
    def category(self):
        return CATEGORY_LABELS[self.role.code]

    @property
    def number(self):
        return crew_equipment_number(self.equipment)

    @property
    def shift_label(self):
        return 'День' if self.shift == WorkShiftType.SHIFT_1 else 'Ночь'

    @property
    def position_label(self):
        if self.position == CREW_SLOT_POSITION_PRIMARY:
            return 'Основное место'
        return SECONDARY_LABELS[SECONDARY_SEATS[self.role.code]]


def _exported_people(value):
    people = []
    person = ''
    # A dense printed roster can place a labelled second seat alongside the primary.
    value = re.sub(r' · (?=(?:Стажёр|Помощник): )', '\n', value)
    for line in value.splitlines():
        line = line.strip()
        if not line or line == 'Специализация отличается' or line.startswith('Бригада '):
            continue
        if line.startswith('Таб. № '):
            number = line.removeprefix('Таб. № ').split(' · ', 1)[0].strip()
            if person and number:
                person += f' [таб. {number}]'
        elif line in {'Стажёр:', 'Помощник машиниста:', 'Помощник или стажёр:', 'Дополнительный участник:'}:
            people.append(person)
            person = ''
        elif line.startswith(('Стажёр: ', 'Помощник: ')):
            people.append(person)
            person = line.partition(': ')[2].strip()
        else:
            person = '' if line == 'Не назначен' else line
    people.append(person)
    return people


ARCHIVED_NAME = re.compile(r'(?<![\w-])([А-ЯЁ][а-яё-]+)[ \t]+([А-ЯЁ])\s*\.\s*([А-ЯЁ])\.?', re.IGNORECASE)
ARCHIVED_CREW_NOTES = {'бел', 'д', 'бел д', 'маш', 'пом'}


def _archived_people(value):
    if value.strip().casefold() in {'ремонт', 'резерв', 'не назначен', '-', '—'}:
        return []
    matches = list(ARCHIVED_NAME.finditer(value))
    if not matches:
        return None
    if len(matches) > 2:
        raise ValidationError('В ячейке больше двух сотрудников. Проверьте экипаж.')
    cursor = 0
    for match in matches:
        note = value[cursor:match.start()].strip(' \t\r\n.,;').casefold()
        if note and note not in ARCHIVED_CREW_NOTES:
            raise ValidationError('В ячейке есть примечание к назначению. Проверьте его вручную.')
        cursor = match.end()
    note = value[cursor:].strip(' \t\r\n.,;').casefold()
    if note and note not in ARCHIVED_CREW_NOTES:
        raise ValidationError('В ячейке есть примечание к назначению. Проверьте его вручную.')
    return [f'{match[1]} {match[2]}.{match[3]}.' for match in matches]



def _past_people(record, date):
    if record.exported:
        return _exported_people(record.value)
    if record.archived_layout and (people := _archived_people(record.value)) is not None:
        return people
    if TRANSITION.fullmatch(record.value):
        raise ValidationError('В ячейке указана замена. Уточните назначение вручную.')
    return _crew_values(record.value, date)


def build_housing_crew_import(board, grouped, member_ids):
    roles = Role.objects.filter(code__in=grouped, is_active=True).in_bulk(field_name='code')
    plans = list(CrewPlan.objects.filter(housing_preparation=board, status=CrewPlanStatus.PREPARATION).order_by('pk'))
    locked_roles = {plan.role_id for plan in plans if plan.preparation_transferred_at}
    occupied = {}
    reserved = set()
    for role, machine, shift, main, second, reported in CrewPlanSlot.objects.filter(plan__in=plans).values_list(
        'plan__role_id', 'equipment_id', 'shift_type', 'employee_id', 'secondary_employee_id', 'reported_employee_id',
    ):
        for position, person in zip(POSITIONS, (main or reported, second)):
            if person:
                occupied[role, machine, shift, position] = person
                reserved.add(person)

    names = defaultdict(list)
    people = {}
    for employee in Employee.objects.select_related('contractor_organization', 'base_specialization', 'personnel_position'):
        if employee.pk in member_ids:
            people[employee.pk] = employee
        if parts := _name_parts(employee.full_name):
            names[parts[0]].append((parts, employee))
    blocked = blocked_off_equipment_ids(max(board.arrival_from, production_work_date()))
    eligible_staff = set(Employee.objects.filter(
        Employee.work_eligibility_q(board.arrival_from), pk__in=member_ids,
        status=Employee.Status.ACTIVE, is_active=True,
    ).values_list('pk', flat=True))
    candidates = []
    messages = []
    skipped = []
    already = 0

    for code, records in grouped.items():
        role = roles.get(code)
        if not role or role.pk in locked_roles:
            messages.append(f'{CATEGORY_LABELS[code]}. Категория недоступна для загрузки.')
            continue
        machines = defaultdict(list)
        for machine in equipment_queryset_for_work_role(code).select_related('equipment_type'):
            number = _number(crew_equipment_number(machine))
            machines[number].append(machine)
            if code == 'crew_roller' and number:
                machines[''].append(machine)
        for record in records:
            label = f'{CATEGORY_LABELS[code]} · {record.address}'
            try:
                previous = _past_people(record, board.arrival_from)
            except ValidationError as error:
                messages.append(f'{label}. {error.messages[0]}')
                continue
            for position, value in zip(POSITIONS, previous):
                if not value or value.casefold() == 'снять':
                    continue
                try:
                    person, _ = _employee_matches(value, names)
                except ValidationError:
                    messages.append(f'{label}. «{value}» — нет однозначного совпадения со справочником.')
                    continue
                if person is None or isinstance(person, list):
                    messages.append(f'{label}. «{value}» — уточните сотрудника вручную.')
                    continue
                if person.pk not in member_ids:
                    skipped.append(f'{person.full_name} · {label}')
                    continue
                targets = machines[_number(record.number)]
                if len(targets) != 1:
                    messages.append(f'{label}. {person.full_name}: проверьте технику № {record.number}.')
                    continue
                seat = DraftSeat(role, targets[0], record.shift, position, person, record.address)
                if occupied.get(seat.key) == person.pk:
                    already += 1
                    continue
                if seat.key in occupied or person.pk in reserved:
                    messages.append(f'{label}. {person.full_name}: место занято или сотрудник уже назначен в плане.')
                    continue
                try:
                    if person.pk not in eligible_staff or person.pk in blocked:
                        raise ValidationError('Сотрудник недоступен для назначения.')
                    _validate_crew_employee(person, role, position=position, check_live_booking=False)
                    validate_employee_equipment_organization(person, targets[0])
                except ValidationError as error:
                    messages.append(f'{label}. {person.full_name}: {error.messages[0]}')
                    continue
                candidates.append(seat)

    employee_counts = Counter(seat.employee.pk for seat in candidates)
    seat_counts = Counter(seat.key for seat in candidates)
    assignments = []
    for seat in candidates:
        if employee_counts[seat.employee.pk] > 1 or seat_counts[seat.key] > 1:
            messages.append(f'{seat.category} · {seat.address}. {seat.employee.full_name}: повтор сотрудника или места в Excel.')
        else:
            assignments.append(seat)

    suited = set(chain.from_iterable(eligible_crew_employee_ids(code) for code in roles))
    remaining = suited & eligible_staff - blocked - reserved - {seat.employee.pk for seat in assignments}
    return {
        'assignments': assignments, 'skipped': sorted(set(skipped)), 'messages': messages,
        'unassigned': sorted(people[pk].full_name for pk in remaining),
        'already': already,
        'versions': [(plan.pk, plan.version) for plan in plans],
    }


def housing_crew_import_snapshot(board, access, file_digest, preview):
    state = (
        board.pk, board.revision, board.arrival_from.isoformat(), access.pk, file_digest, preview['versions'],
        [(seat.key, seat.employee.pk) for seat in preview['assignments']],
        preview['skipped'], preview['messages'], preview['unassigned'], preview['already'],
    )
    return sha256(json.dumps(state, ensure_ascii=False).encode()).hexdigest()


def confirm_housing_crew_import(board, access, preview, *, snapshot, confirmation):
    try:
        submitted = signing.loads(confirmation, salt=CONFIRMATION_SALT, max_age=1800)
    except signing.BadSignature:
        submitted = None
    if submitted != snapshot:
        raise ValidationError('План, состав заезда или файл изменился. Проверьте обновлённый результат.', code='stale_version')
    # The caller locks the housing card for the entire confirmation transaction.
    plans = {}
    for seat in preview['assignments']:
        if seat.role.pk not in plans:
            plans[seat.role.pk] = open_housing_crew(board, role=seat.role, actor=access.employee)
        plan = plans[seat.role.pk]
        plans[seat.role.pk] = update_crew_draft_slot(
            plan=plan, equipment=seat.equipment, shift_type=seat.shift, position=seat.position,
            employee=seat.employee, expected_version=plan.version, actor=access.employee, allow_preparation=True,
        )

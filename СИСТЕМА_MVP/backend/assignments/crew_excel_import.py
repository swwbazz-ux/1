import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from io import BytesIO

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from openpyxl import load_workbook

from rotations.arrival_roster_parser import validate_xlsx_archive
from rotations.employee_watch_profile_changes import watch_profiles_on_date
from users.models import Employee, Role

from .crew_categories import AUXILIARY_CATEGORIES, CATEGORY_LABELS, crew_equipment_number
from .deputy_scope import _deputy_brigades, _deputy_extensions, _in_deputy_roster
from .models import CrewPlanSlot, WorkShiftType
from .services import (
    CREW_SLOT_POSITION_PRIMARY,
    CREW_SLOT_POSITION_SECONDARY,
    WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES,
    _locked_deputy_publish_access,
    _validate_crew_employee,
    get_or_create_crew_draft,
    production_work_date,
    _publish_crew_plan_once,
    validate_plan_crew_bookings,
    validate_employee_equipment_organization,
)


MAX_FILE_SIZE = 2 * 1024 * 1024
MAX_ROWS = 400
CREW_EXPORT_HEADERS = ('Вид техники', '№', 'День', 'Ночь')
LEGACY_CREW_EXPORT_HEADERS = ('№', 'Вид техники', 'День', 'Ночь')
CREW_EXPORT_TYPES = {
    **WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES,
    **{code: category.equipment_type for code, category in AUXILIARY_CATEGORIES.items()},
}
CREW_TRUCK_TYPES = {
    'belaz': 'Самосвал БелАЗ',
    'nhl': 'Самосвал NHL',
    'other': CREW_EXPORT_TYPES['driver'],
}
CREW_REPAIR_SUFFIX = ' · ремонт'
CONFIRMATION_SALT = 'deputy-crew-excel-replace'
EXCEL_CATEGORIES = {
    'самосвал': 'driver', 'экскаватор': 'excavator_operator', 'робот': 'driver',
    'вахтовый автобус': 'crew_bus', 'кдм': 'crew_kdm', 'прм': 'crew_prm',
    'планировщик': 'crew_planner', 'бульдозер': 'crew_dozer', 'колесник': 'crew_wheel_dozer',
    'грейдер': 'crew_grader', 'каток': 'crew_roller', 'тягач': 'crew_tractor',
}
SHIFT_COLUMNS = (WorkShiftType.SHIFT_1, WorkShiftType.SHIFT_2)
TRANSITION = re.compile(
    r'(.+?)\s*\(\s*(до|по)\s*(\d{1,2})\s*\.\s*(\d{1,2})\s*\.?\s*\)\s*затем\s+(.+)',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExcelSlot:
    number: str
    shift: str
    value: str
    address: str
    exported: bool = False
    archived_layout: bool = False


class CrewExcelSheetChoiceRequired(Exception):
    def __init__(self, names):
        self.names = names


class DraftConfirmationRequired(Exception):
    def __init__(self, categories, token):
        self.categories = categories
        self.token = token


class EmployeeChoiceRequired(Exception):
    def __init__(self, choices, errors):
        self.choices = choices
        self.errors = errors


def _text(value):
    return str(value).strip() if value is not None else ''


def _key(value):
    return value.casefold().replace('ё', 'е')


def _number(value):
    text = _text(value).upper()
    return str(int(text)) if re.fullmatch(r'[0-9]+', text) else text


def read_crew_excel(payload, *, allow_export=False, sheet_name=''):
    if not payload or len(payload) > MAX_FILE_SIZE:
        raise ValidationError('Выбери файл .xlsx размером до 2 МБ.')
    try:
        validate_xlsx_archive(payload)
        workbook = load_workbook(BytesIO(payload), read_only=True, keep_links=False)
    except ValidationError:
        raise
    except Exception as error:
        raise ValidationError('Не удалось открыть файл .xlsx.') from error

    slots = defaultdict(list)
    skipped = Counter()
    try:
        if allow_export:
            sheet, layout = _previous_crew_sheet(workbook, sheet_name)
            if layout in ('export', 'compact'):
                return _read_exported_crew_excel(sheet, compact=layout == 'compact')
            if layout == 'archive':
                return _read_archived_crew_excel(sheet)
        else:
            if 'Лист1' not in workbook.sheetnames:
                raise ValidationError('В книге нужен лист «Лист1» с расстановкой.')
            sheet = workbook['Лист1']
        rows = sheet.iter_rows(max_col=4, max_row=MAX_ROWS + 1)
        header = next(rows)
        if [_key(_text(cell.value)) for cell in header[2:]] != ['смена 1', 'смена 2']:
            raise ValidationError('В C1 и D1 нужны заголовки «смена 1» и «смена 2».')
        for index, cells in enumerate(rows, start=2):
            category, number, *assignments = [_text(cell.value) for cell in cells]
            if not category and not number and not any(assignments):
                break
            if index > MAX_ROWS:
                raise ValidationError(f'Таблица расстановки должна занимать до {MAX_ROWS} строк.')
            if any(cell.data_type == 'f' for cell in cells):
                raise ValidationError(f'Строка {index}. Замени формулы готовыми значениями.')
            key = _key(category)
            role_code = EXCEL_CATEGORIES.get(key)
            if not role_code and key.split(' ', 1)[0] in {'самосвал', 'экскаватор'}:
                role_code = EXCEL_CATEGORIES[key.split(' ', 1)[0]]
            if key == 'робот' and _number(number) != '53':
                raise ValidationError(f'B{index}. Для робота ожидается номер 53.')
            if not role_code:
                if not category:
                    raise ValidationError(f'Строка {index}. Укажи тип техники в столбце A.')
                skipped[category] += 1
                continue
            if not number and role_code != 'crew_roller':
                raise ValidationError(f'Строка {index}. Укажи номер техники в столбце B.')
            for field, shift, value in zip('CD', SHIFT_COLUMNS, assignments):
                if len(value) > 300:
                    raise ValidationError(f'{field}{index}. В ячейке слишком длинное назначение.')
                if value:
                    slots[role_code].append(ExcelSlot(number, shift, value, f'{field}{index}'))
    except (ValidationError, CrewExcelSheetChoiceRequired):
        raise
    except Exception as error:
        raise ValidationError('Не удалось прочитать строки расстановки.') from error
    finally:
        workbook.close()
    if not slots:
        raise ValidationError('На «Лист1» нет заполненных назначений по технике.')
    return slots, skipped


def _archived_crew_columns(sheet):
    header = list(sheet.iter_rows(max_row=2, max_col=16, values_only=True))
    if len(header) != 2:
        return []
    first, second = [tuple(_key(_text(value)) for value in row) for row in header]
    return [
        col for col in range(len(first) - 3)
        if first[col:col + 2] == ('гто', 'г/м') and second[col + 2:col + 4] == ('1', '2')
    ]


def _previous_crew_sheet(workbook, requested):
    recognized = {}
    for sheet in workbook.worksheets:
        if sheet.sheet_state != 'visible':
            continue
        if [_key(_text(sheet[cell].value)) for cell in ('C1', 'D1')] == ['смена 1', 'смена 2']:
            recognized[sheet.title] = (sheet, 'standard')
        elif tuple(_text(sheet[f'{column}2'].value) for column in 'ABCD') in (
            CREW_EXPORT_HEADERS, LEGACY_CREW_EXPORT_HEADERS,
        ):
            recognized[sheet.title] = (sheet, 'compact')
        elif [_text(sheet[f'{column}7'].value) for column in 'ACD'] == ['Техника', 'Первая смена', 'Вторая смена']:
            recognized[sheet.title] = (sheet, 'export')
        elif _archived_crew_columns(sheet):
            recognized[sheet.title] = (sheet, 'archive')
    if not recognized:
        raise ValidationError('В книге не найдена таблица с техникой и двумя сменами.')
    if requested not in recognized and (requested or len(recognized) > 1):
        raise CrewExcelSheetChoiceRequired(list(recognized))
    return recognized[requested] if requested else next(iter(recognized.values()))


def _read_archived_crew_excel(sheet):
    columns = _archived_crew_columns(sheet)
    grouped = defaultdict(list)
    skipped = Counter()
    for row_number, row in enumerate(
        sheet.iter_rows(min_row=3, max_row=MAX_ROWS + 1, max_col=max(columns) + 4), start=3,
    ):
        for col in columns:
            cells = row[col:col + 4]
            category, number, *assignments = [_text(cell.value) for cell in cells]
            if not any((category, number, *assignments)):
                continue
            if row_number > MAX_ROWS:
                raise ValidationError(f'Таблица расстановки должна занимать до {MAX_ROWS} строк.')
            key = _key(category)
            role = EXCEL_CATEGORIES.get(key)
            if not role and key.split(' ', 1)[0] in {'самосвал', 'экскаватор', 'планировщик'}:
                role = EXCEL_CATEGORIES[key.split(' ', 1)[0]]
            if not role or (not number and role != 'crew_roller'):
                if category:
                    skipped[category] += 1
                continue
            if key == 'робот' and _number(number) != '53':
                raise ValidationError(f'Строка {row_number}. Для робота ожидается номер 53.')
            if any(cell.data_type == 'f' for cell in cells):
                raise ValidationError(f'Строка {row_number}. Замени формулы готовыми значениями.')
            for cell, shift, value in zip(cells[2:], SHIFT_COLUMNS, assignments):
                if len(value) > 300:
                    raise ValidationError(f'{cell.coordinate}. В ячейке слишком длинное назначение.')
                if value:
                    grouped[role].append(ExcelSlot(number, shift, value, cell.coordinate, archived_layout=True))
    if not grouped:
        raise ValidationError('В выбранном листе нет заполненных назначений по технике.')
    return grouped, skipped


def _read_exported_crew_excel(sheet, *, compact):
    start = 3 if compact else 8
    type_column = 'A' if compact and _text(sheet['A2'].value) == 'Вид техники' else 'B'
    category = '' if compact else _text(sheet['A3'].value).removeprefix('Категория: ')
    # Older reports used the plural tab labels instead of the individual machine type.
    roles = {label: code for code, label in CATEGORY_LABELS.items()}
    if compact:
        roles.update({label: code for code, label in CREW_EXPORT_TYPES.items()})
        roles.update(dict.fromkeys(CREW_TRUCK_TYPES.values(), 'driver'))
    multi = compact or (category == 'Все виды техники' and _text(sheet['B7'].value) == 'Вид техники')
    if not multi and category not in roles:
        raise ValidationError('Не удалось определить категорию в выгрузке расстановки.')
    records = defaultdict(list)
    rows = sheet.iter_rows(min_row=start, max_row=MAX_ROWS + start, max_col=4)
    for row_number, cells in enumerate(rows, start=start):
        number, label, *assignments = [_text(cell.value) for cell in cells]
        if type_column == 'A':
            label, number = number, label
        if compact and label == 'Резерв' and not number and not any(assignments):
            # Весь следующий раздел содержит только профессии и фамилии для печати.
            break
        if not number and not any(assignments) and not (compact and label):
            break
        if row_number >= MAX_ROWS + start:
            raise ValidationError(f'Таблица расстановки должна занимать до {MAX_ROWS} строк.')
        if any(cell.data_type == 'f' for cell in cells):
            raise ValidationError(f'Строка {row_number}. Замени формулы готовыми значениями.')
        if compact:
            label = label.removesuffix(CREW_REPAIR_SUFFIX).removesuffix('\nВ РЕМОНТЕ')
        role = roles.get(label if multi else category)
        if not role:
            raise ValidationError(f'{type_column}{row_number}. Неизвестный вид техники.')
        number = number.removesuffix(' · Робот')
        for field, shift, value in zip('CD', SHIFT_COLUMNS, assignments):
            if len(value) > 400:
                raise ValidationError(f'{field}{row_number}. В ячейке слишком длинное назначение.')
            if value and value != 'Не назначен':
                records[role].append(ExcelSlot(number, shift, value, f'{field}{row_number}', exported=True))
    if not records:
        raise ValidationError('В выгрузке нет заполненных назначений по технике.')
    return dict(records), {}



def _name_parts(value):
    return tuple(re.findall(r'[а-яa-z-]+', _key(value)))


def _crew_values(value, work_date):
    transition = TRANSITION.fullmatch(value)
    if transition:
        before, bound, day, month, after = transition.groups()
        try:
            cutoff = date(work_date.year, int(month), int(day))
        except ValueError as error:
            raise ValidationError('Проверь дату замены сотрудника.') from error
        if work_date == cutoff and _key(bound) == 'до':
            raise ValidationError('На дату замены укажи одного сотрудника без примечания «затем».')
        value = before if work_date <= cutoff else after
    values = [
        re.sub(r'\s*\([^()]*\)\s*$', '', part).strip()
        for part in re.split(r'[,\n]+', value)
        if part.strip()
    ]
    if not 1 <= len(values) <= 2:
        raise ValidationError('Укажи одного сотрудника или два имени для экипажа.')
    return values


def _similar_directory_names(parts, names, personnel_number):
    if len(parts) not in (2, 3) or any(len(part) < 2 for part in parts):
        return []
    ranked = {}
    for surname_group in names.values():
        for tokens, employee in surname_group:
            if personnel_number is not None and employee.personnel_number != personnel_number:
                continue
            if len(tokens) < len(parts):
                continue
            differences = [(source, target) for source, target in zip(parts, tokens) if source != target]
            if len(differences) != 1:
                continue
            source, target = differences[0]
            score = SequenceMatcher(None, source, target).ratio()
            # A full three-part name has two corroborating fields. For a short
            # name, also require a close spelling of the differing field.
            if len(parts) == 3 or score >= 0.75:
                ranked[employee.pk] = (score, employee)
    ranked_people = sorted(ranked.values(), key=lambda item: (-item[0], item[1].full_name, item[1].pk))
    return [employee for _, employee in ranked_people]


def _employee_matches(value, names):
    if _key(value) == 'снять':
        return None, None
    name, separator, number = value.partition(' [таб. ')
    if separator and not number.endswith(']'):
        raise ValidationError('Проверь табельный номер в квадратных скобках.')
    parts = _name_parts(name)
    candidates = []
    if parts:
        for tokens, employee in names.get(parts[0], ()):
            if separator and employee.personnel_number != number[:-1]:
                continue
            if len(parts) <= len(tokens) and all(
                source == target or (i > 0 and len(source) == 1 and target.startswith(source))
                for i, (source, target) in enumerate(zip(parts, tokens))
            ):
                candidates.append(employee)
    if len(candidates) == 1:
        return candidates[0], None
    if candidates:
        return sorted(candidates, key=lambda employee: (employee.full_name, employee.personnel_number, employee.pk)), None
    similar = _similar_directory_names(parts, names, number[:-1] if separator else None)
    if similar:
        return similar, 5
    raise ValidationError(
        f'Среди действующих сотрудников справочника нет совпадения для «{value}». '
        'Проверь написание ФИО и статус карточки.'
    )


def _resolve_crew(grouped, work_date, selections, *, actor, plans):
    names = defaultdict(list)
    for employee in Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE):
        parts = _name_parts(employee.full_name)
        if parts:
            names[parts[0]].append((parts, employee))

    resolved = {}
    choices = []
    accepted = {}
    errors = []
    for plan, slots in plans:
        ambiguous = []
        for record in grouped[plan.role.code]:
            try:
                values = _crew_values(record.value, work_date)
            except ValidationError as error:
                errors.extend(f'{record.address}. {message}' for message in error.messages)
                continue
            staff = []
            for position, value in enumerate(values, start=1):
                try:
                    match, limit = _employee_matches(value, names)
                except ValidationError as error:
                    errors.extend(f'{record.address}. {message}' for message in error.messages)
                    staff.append(None)
                    continue
                if isinstance(match, list):
                    field = f'employee_{record.address}_{position}'
                    ambiguous.append((field, record, value, position, match, limit))
                    match = None
                staff.append(match)
            resolved[record.address] = staff
        candidates = {person.pk: person for _, _, _, _, options, _ in ambiguous for person in options}
        allowed = _allowed_import_people(actor, plan, slots, candidates)
        for field, record, value, position, matches, limit in ambiguous:
            options = [person for person in matches if person.pk in allowed][:limit]
            if not options:
                errors.append(f'{record.address}. Среди совпадений нет сотрудника этой вахты на дату расстановки.')
                continue
            selected = next((person for person in options if str(person.pk) == selections.get(field)), None)
            if selected is None:
                choices.append({'field': field, 'record': record, 'source': value,
                                'position': position, 'options': options})
            else:
                accepted[field] = selected.pk
                resolved[record.address][position - 1] = selected
    if choices:
        raise EmployeeChoiceRequired(choices, errors)
    if errors:
        raise ValidationError(errors)
    return resolved, accepted


def _assigned_crew(slot):
    return slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id


def _baseline_crew(slot):
    return slot.baseline_employee_id, slot.baseline_secondary_employee_id, slot.baseline_reported_employee_id


def _allowed_import_people(actor, plan, slots, people):
    # Existing occupants can be moved within their plan, as in the placement editor.
    booked = {pk for slot in slots for pk in (*_assigned_crew(slot), *_baseline_crew(slot)) if pk}
    people = {pk: person for pk, person in people.items() if pk not in booked}
    if not people:
        return booked
    scope = _deputy_brigades(actor)
    profiles = watch_profiles_on_date(plan.work_date, people)
    extensions = _deputy_extensions(actor, plan.work_date, employee_ids=people)
    return booked | {pk for pk, person in people.items() if _in_deputy_roster(person, scope, extensions, profiles)}


def _check_import_watch(actor, plan, slots, records, resolved):
    people = {person.pk: person for record in records for person in resolved[record.address] if person}
    allowed = _allowed_import_people(actor, plan, slots, people)
    if people.keys() - allowed:
        raise ValidationError([
            f'{record.address}. Сотрудник не входит в эту вахту на дату расстановки.'
            for record in records if any(person and person.pk not in allowed for person in resolved[record.address])
        ])


def _stage_plan(plan, slots, records, resolved, actor, *, factual=False):
    original = {slot.pk: _assigned_crew(slot) for slot in slots}
    by_number = defaultdict(list)
    for slot in slots:
        slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id = _baseline_crew(slot)
        key = (_number(crew_equipment_number(slot.equipment)), slot.shift_type)
        by_number[key].append(slot)
        if plan.role.code == 'crew_roller' and key[0]:
            by_number[('', slot.shift_type)].append(slot)
    coordinates = {}
    errors = []
    for record in records:
        matching_slots = by_number.get((_number(record.number), record.shift), ())
        if len(matching_slots) != 1:
            errors.append(f'{record.address}. Номер техники «{record.number}» не найден или неоднозначен.')
            continue
        slot = matching_slots[0]
        if slot.pk in coordinates:
            errors.append(f'{record.address}. Техника и смена уже указаны в {coordinates[slot.pk]}.')
            continue
        coordinates[slot.pk] = record.address
        try:
            staff = resolved[record.address]
            reported_id = None
            for employee, position in zip(staff, (CREW_SLOT_POSITION_PRIMARY, CREW_SLOT_POSITION_SECONDARY)):
                if employee is not None:
                    try:
                        _validate_crew_employee(employee, plan.role, position=position)
                    except ValidationError as error:
                        if not (
                            factual and error.code == 'invalid_work_category'
                            and position == CREW_SLOT_POSITION_PRIMARY
                        ):
                            raise
                        reported_id = employee.pk
                    validate_employee_equipment_organization(employee, slot.equipment)
        except ValidationError as error:
            errors.extend(f'{record.address}. {message}' for message in error.messages)
            continue
        primary = staff[0].pk if staff[0] else None
        if len(staff) == 2:
            secondary = staff[1].pk if staff[1] else None
        else:
            secondary = slot.secondary_employee_id if primary else None
        slot.employee_id = None if reported_id else primary
        slot.secondary_employee_id = secondary
        slot.reported_employee_id = reported_id
    if errors:
        raise ValidationError(errors)

    occupied = {}
    for slot in slots:
        label = coordinates.get(slot.pk) or f'№ {slot.equipment.garage_number}, {slot.get_shift_type_display()}'
        for employee_id in _assigned_crew(slot):
            if employee_id is not None:
                if employee_id in occupied:
                    raise ValidationError(f'{label} и {occupied[employee_id]}. Сотрудник оказался назначен дважды.')
                occupied[employee_id] = label
    changed = [slot for slot in slots if original[slot.pk] != _assigned_crew(slot)]
    if changed:
        CrewPlanSlot.objects.filter(pk__in=[slot.pk for slot in changed]).update(
            employee=None, secondary_employee=None, reported_employee=None,
        )
        CrewPlanSlot.objects.bulk_update(changed, ['employee', 'secondary_employee', 'reported_employee'])
        plan.updated_by = actor
        plan.version += 1
        plan.save(update_fields=['updated_by', 'updated_at', 'version'])
    return sum(_assigned_crew(slot) != _baseline_crew(slot) for slot in slots)


def _require_draft_confirmation(plans, *, confirmation, file_digest, work_date, access):
    revisions = []
    categories = []
    for plan, slots in plans:
        edited = sum(_assigned_crew(slot) != _baseline_crew(slot) for slot in slots)
        draft_version = [plan.pk, plan.version] if edited else None
        revisions.append([plan.role.code, plan.revision, draft_version])
        if edited:
            categories.append((plan.role.code, edited))
    expected = [access.pk, work_date.isoformat(), file_digest, revisions]
    if confirmation:
        try:
            supplied = signing.loads(confirmation, salt=CONFIRMATION_SALT)
        except signing.BadSignature:
            supplied = None
        if supplied == expected:
            return
        if not categories:
            raise ValidationError('Файл или расстановка изменились. Запусти импорт ещё раз.')
    if categories:
        raise DraftConfirmationRequired(categories, signing.dumps(expected, salt=CONFIRMATION_SALT))


@transaction.atomic
def publish_crew_excel(
    grouped, *, work_date, access, file_digest, confirmation='', factual=False, selections=None,
):
    if work_date != production_work_date():
        raise ValidationError('Производственные сутки изменились. Открой форму загрузки заново.')
    actor, actor_access = _locked_deputy_publish_access(actor_access=access, actor=access.employee)
    plans = []
    for code in sorted(grouped):
        role = Role.objects.filter(code=code, is_active=True).first()
        if role is None:
            raise ValidationError('Категория техники недоступна для публикации.')
        plan, _ = get_or_create_crew_draft(role=role, work_date=work_date, actor=actor)
        slots = list(plan.slots.select_for_update(of=('self',)).select_related('equipment__equipment_type'))
        plans.append((plan, slots))
    resolved, accepted = _resolve_crew(grouped, work_date, selections or {}, actor=actor, plans=plans)
    if accepted:
        selection_key = ','.join(f'{field}={pk}' for field, pk in sorted(accepted.items()))
        file_digest = f'{file_digest}:{selection_key}'
    if factual:
        file_digest = f"factual:{file_digest}"
    _require_draft_confirmation(
        plans, confirmation=confirmation, file_digest=file_digest, work_date=work_date, access=actor_access,
    )
    publications = []
    for plan, slots in plans:
        records = grouped[plan.role.code]
        _check_import_watch(actor, plan, slots, records, resolved)
        changed = _stage_plan(plan, slots, records, resolved, actor, factual=factual)
        if changed:
            published = _publish_crew_plan_once(
                plan=plan, expected_version=plan.version, actor=actor, actor_access=actor_access,
            )
            publications.append((published, changed))
    # Validate the final workbook as one transaction so a slot cleared on a later
    # sheet/category does not look like a second booking.
    # A confirmed import can restore a draft to baseline without publishing a revision.
    # Reserve those people too, as manual slot edits take the same employee row locks.
    occupants = {pk for _, slots in plans for slot in slots for pk in _assigned_crew(slot) if pk}
    list(Employee.objects.select_for_update().filter(pk__in=occupants).order_by('pk').values_list('pk', flat=True))
    for plan, _ in plans:
        validate_plan_crew_bookings(plan)
    return publications

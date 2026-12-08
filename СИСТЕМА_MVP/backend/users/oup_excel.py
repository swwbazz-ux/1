import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from hashlib import sha256
from pathlib import PurePath
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from django.core.exceptions import ValidationError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from core.models import bump_operational_state

from .models import Employee, PersonnelDepartment, PersonnelPosition, WorkSchedule
from .oup_services import log_oup_action
from .oup_undo import (
    OUP_ACTION_BULK_EMPLOYEE_CREATED,
    OUP_ACTION_BULK_EMPLOYEE_UPDATED,
)
from .work_profiles import legacy_work_category_for_specialization, resolve_base_specialization


HEADERS = {
    'сотрудник': 'full_name',
    'фио': 'full_name',
    'табельный номер': 'personnel_number',
    'пол': 'sex',
    'дата рождения': 'birth_date',
    'дата приема': 'hired_at',
    'физическое лицо.мобильный телефон': 'phone',
    'мобильный телефон': 'phone',
    'приказ о приеме.подразделение': 'department',
    'подразделение': 'department',
    'должность': 'position',
    'график работы': 'schedule',
    'состояние': 'state',
}
LABELS = {
    'personnel_number': 'Табельный номер',
    'full_name': 'ФИО',
    'sex': 'Пол',
    'birth_date': 'Дата рождения',
    'hired_at': 'Дата приёма',
    'phone': 'Телефон',
    'department': 'Подразделение',
    'position': 'Должность',
    'work_schedule': 'График работы',
    'brigade_number': 'Бригада',
}
BASIC_FIELDS = ('full_name', 'sex', 'birth_date', 'hired_at', 'phone')
KNOWN_WORK_STATES = {
    '', 'работа', 'болезнь', 'отпуск основной', 'дополнительный отпуск',
    'дополнительные выходные дни (оплачиваемые)',
}
NUMBER_PATTERN = re.compile(r'[0-9]{1,64}')
SCHEDULE_PATTERN = re.compile(r'(?P<name>.+?)\s+бригада\s*№?\s*(?P<brigade>[1-4])$', re.I)
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_ROWS = 2500
MAX_COLUMNS = 100


def _text(value):
    return ' '.join(str(value).split()) if value is not None else ''


def _key(value):
    return _text(value).casefold().replace('ё', 'е')


def _number(cell):
    value = cell.value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if float(value).is_integer() and 0 <= value < 10**15:
            number = str(int(value))
            fmt = cell.number_format
            return number.zfill(len(fmt)) if re.fullmatch(r'0{2,64}', fmt) else number
    return _text(value)


def _header_columns(cells):
    columns = {}
    for index, cell in enumerate(cells):
        field = HEADERS.get(_key(cell.value))
        if field:
            columns.setdefault(field, []).append(index)
    if {'personnel_number', 'full_name'} <= columns.keys():
        if any(len(indexes) > 1 for indexes in columns.values()):
            raise ValidationError('В таблице повторяются заголовки кадровых колонок. Оставьте по одной колонке каждого вида.')
        return {field: indexes[0] for field, indexes in columns.items()}
    return {}


def read_export(upload):
    if PurePath(upload.name).suffix.lower() != '.xlsx' or upload.size > MAX_FILE_BYTES:
        raise ValidationError('Выберите файл .xlsx размером до 5 МБ.')
    try:
        with ZipFile(upload) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES:
                raise ValidationError('Таблица слишком велика для проверки.')
        upload.seek(0)
        workbook = load_workbook(upload, read_only=True, keep_links=False)
        try:
            sheets = []
            for sheet in workbook.worksheets:
                rows = sheet.iter_rows(max_col=MAX_COLUMNS, max_row=MAX_ROWS + 1)
                for line, cells in enumerate(rows, 1):
                    if line > 50:
                        break
                    columns = _header_columns(cells)
                    if columns:
                        sheets.append((sheet, line, columns))
                        break
            if len(sheets) != 1:
                raise ValidationError('Нужен один лист с колонками «Сотрудник» и «Табельный номер».')
            sheet, header, columns = sheets[0]
            if sheet.max_row is not None and sheet.max_row > MAX_ROWS:
                raise ValidationError(f'В таблице больше {MAX_ROWS} строк. Разделите выгрузку на части.')
            rows = []
            for line, cells in enumerate(
                sheet.iter_rows(min_row=header + 1, max_col=max(columns.values()) + 1, max_row=MAX_ROWS + 1),
                header + 1,
            ):
                if line > MAX_ROWS and any(cell.value is not None for cell in cells):
                    raise ValidationError(f'В таблице больше {MAX_ROWS} строк. Разделите выгрузку на части.')
                values = {
                    field: (_number(cells[index]) if field == 'personnel_number' else _text(cells[index].value))
                    for field, index in columns.items()
                }
                if not any(values.values()):
                    continue
                invalid = any(cells[index].data_type in {'f', 'e'} for index in columns.values())
                too_long = any(len(value) > 255 for value in values.values())
                rows.append({
                    'line': line, 'values': {field: value[:255] for field, value in values.items()},
                    'invalid': invalid or too_long,
                })
            if not rows:
                raise ValidationError('В выгрузке нет строк сотрудников.')
            return rows
        finally:
            workbook.close()
    except (BadZipFile, InvalidFileException, ParseError, KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
        raise ValidationError('Excel не удалось прочитать. Откройте выгрузку в Excel, сохраните её как .xlsx и повторите.') from error


def _display(field, value):
    if field == 'sex':
        return dict(Employee.Sex.choices).get(value, '—')
    if isinstance(value, date):
        return value.strftime('%d.%m.%Y')
    return str(value) if value else '—'


def _date(value):
    for fmt in ('%d.%m.%Y', '%Y-%m-%d', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError


def _basic_fields(values):
    result = {field: values[field] for field in BASIC_FIELDS if values.get(field)}
    for field in ('birth_date', 'hired_at'):
        if field in result:
            try:
                result[field] = _date(result[field])
            except ValueError as error:
                raise ValidationError(f'{LABELS[field]}. Укажите дату в формате ДД.ММ.ГГГГ.') from error
    if 'sex' in result:
        sex = {'мужской': Employee.Sex.MALE, 'женский': Employee.Sex.FEMALE}.get(_key(result['sex']))
        if sex is None:
            raise ValidationError('Проверьте значение в колонке «Пол».')
        result['sex'] = sex
    if 'phone' in result:
        digits = re.sub(r'\D', '', result['phone'])
        if len(digits) == 10 and digits.startswith('9'):
            digits = '7' + digits
        if len(digits) == 11 and digits.startswith('8'):
            digits = '7' + digits[1:]
        if not re.fullmatch(r'7[0-9]{10}', digits):
            raise ValidationError('Проверьте мобильный телефон в выгрузке.')
        result['phone'] = '+' + digits
    return result


def _catalogue(queryset):
    records = defaultdict(list)
    for record in queryset.filter(is_active=True):
        records[_key(record.name)].append(record)
    return {name: matches[0] for name, matches in records.items() if len(matches) == 1}


def _position_and_department(item, values, fields, employee, positions, departments):
    if name := values.get('position'):
        position = positions.get(_key(name))
        if position is None:
            if not employee or _key(name) != _key(employee.position):
                raise ValidationError('Сверьте должность с действующим справочником должностей.')
        elif not employee or employee.personnel_position_id != position.id:
            specialization = resolve_base_specialization(
                personnel_position=position, previous=employee.base_specialization if employee else None,
            )
            category = legacy_work_category_for_specialization(specialization)
            if employee and (
                employee.base_specialization_id != getattr(specialization, 'id', None)
                or employee.work_category != category
            ):
                raise ValidationError('Должность меняет производственную специализацию или категорию. Проверьте её в карточке сотрудника.')
            fields.update(
                position=position.name, personnel_position=position, base_specialization=specialization,
                work_category=category,
            )
    if name := values.get('department'):
        department = departments.get(_key(name))
        if department is None:
            if not employee or _key(name) != _key(employee.department):
                raise ValidationError('Сверьте подразделение с действующим справочником подразделений.')
        elif not employee or employee.personnel_department_id != department.id:
            fields.update(department=department.name, personnel_department=department)
            if employee and _key(employee.personnel_department or employee.department) != _key(department.name):
                item['review'].append('В файле указано подразделение из приказа о приёме. Подтвердите, что оно актуально.')


def _schedule(item, name, fields, employee, schedules):
    if not name:
        return
    match = SCHEDULE_PATTERN.fullmatch(name)
    schedule_name = match['name'] if match else name
    brigade = int(match['brigade']) if match else None
    schedule = schedules.get(_key(schedule_name))
    if employee:
        if (
            _key(name) != _key(employee.rotation)
            and (_key(schedule_name) != _key(employee.work_schedule) or brigade != employee.brigade_number)
        ):
            item['notes'].append(f'В файле указан график «{name}». Рабочий график и бригада меняются отдельно.')
        return
    if not schedule or bool(schedule.brigade_count) != bool(brigade) or (brigade and brigade > schedule.brigade_count):
        raise ValidationError('Для новой карточки сверяйте график и номер бригады с кадровым справочником.')
    fields.update(
        work_schedule=schedule, brigade_number=brigade,
        rotation=f'{schedule.name} Бригада №{brigade}' if brigade else schedule.name,
    )


def _identity(item, values, employee, homonyms, fields):
    if employee is None:
        birth = fields.get('birth_date')
        if birth and any(candidate.birth_date == birth for candidate in homonyms):
            raise ValidationError('В базе есть карточка с таким ФИО и датой рождения. Уточните её табельный номер.')
        if homonyms:
            item['review'].append('В базе есть тёзки. Сверьте даты рождения перед созданием отдельной карточки.')
        return
    different_name = _key(employee.full_name) != _key(values['full_name'])
    different_birth = bool(employee.birth_date and fields.get('birth_date') and employee.birth_date != fields['birth_date'])
    if different_name and (different_birth or not (employee.birth_date and fields.get('birth_date'))):
        raise ValidationError('ФИО различаются, а дата рождения не подтверждает совпадение. Проверьте табельный номер.')
    if different_name or different_birth:
        item['review'].append('Табельный номер совпадает, но ФИО или дата рождения различаются. Сверьте обе записи.')


def _item(source, number, matched, homonyms, duplicates, positions, departments, schedules):
    values = source['values']
    employee = matched[0] if len(matched) == 1 else None
    item = {
        'line': source['line'], 'personnel_number': number, 'full_name': values.get('full_name', ''),
        'source_birth': values.get('birth_date', ''), 'source_department': values.get('department', ''),
        'source_position': values.get('position', ''), 'employee': employee,
        'candidates': matched if matched else homonyms[:5], 'changes': [], 'review': [], 'notes': [],
        'fields': {}, 'status': 'blocked', 'reason': '',
    }
    try:
        if source['invalid']:
            raise ValidationError('В кадровой колонке есть формула, ошибка Excel или слишком длинное значение.')
        if not NUMBER_PATTERN.fullmatch(number):
            raise ValidationError('Укажите табельный номер цифрами.')
        if number in duplicates:
            raise ValidationError('Этот табельный номер повторяется в файле. Уточните номер или пропустите лишнюю строку.')
        if len(matched) > 1:
            raise ValidationError('В справочнике несколько карточек с этим номером. Проверьте их перед обновлением.')
        if not item['full_name']:
            raise ValidationError('В строке нет ФИО.')
        if employee and (
            employee.is_protected or employee.status != Employee.Status.ACTIVE or not employee.is_active
            or employee.employment_type != Employee.EmploymentType.STAFF
        ):
            raise ValidationError('Карточка защищена, неактивна или относится к подрядчику.')
        if _key(values.get('state')) not in KNOWN_WORK_STATES:
            raise ValidationError(f'Кадровое состояние в файле «{values["state"]}» требует отдельной проверки.')
        if employee is None and not all(values.get(field) for field in ('hired_at', 'position', 'department')):
            raise ValidationError('Для новой карточки укажите дату приёма, должность и подразделение.')
        fields = _basic_fields(values)
        _identity(item, values, employee, homonyms, fields)
        _position_and_department(item, values, fields, employee, positions, departments)
        _schedule(item, values.get('schedule'), fields, employee, schedules)
        if employee is None:
            fields['personnel_number'] = number
        for field in ('position', 'department', 'rotation'):
            if len(fields.get(field, '')) > Employee._meta.get_field(field).max_length:
                raise ValidationError('Название из кадрового справочника слишком длинное для карточки. Проверьте его перед загрузкой.')
    except ValidationError as error:
        item['reason'] = error.messages[0]
        return item

    item['fields'] = {
        field: value for field, value in fields.items()
        if employee is None or value != getattr(employee, field)
    }
    item['changes'] = [
        (LABELS[field], _display(field, getattr(employee, field, None)), _display(field, value))
        for field, value in item['fields'].items() if field in LABELS
    ]
    if employee:
        for field in ('position', 'department'):
            reference = item['fields'].get(f'personnel_{field}')
            if reference and field not in item['fields']:
                item['changes'].append((LABELS[field], 'Текстовое значение', f'{reference} · из справочника'))
    item['status'] = 'updated' if employee else 'created'
    if not item['fields']:
        item['status'] = 'unchanged'
    return item


def _digest(data):
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def build_preview(draft, *, lock=False):
    numbers = {
        str(source['line']): draft['numbers'].get(str(source['line']), source['values'].get('personnel_number', ''))
        for source in draft['rows']
    }
    skipped = set(draft['skipped'])
    duplicates = {n for n, count in Counter(n for line, n in numbers.items() if line not in skipped).items() if count > 1}
    existing = (
        Employee.objects.filter(personnel_number__in=set(numbers.values()))
        .select_related('base_specialization', 'work_schedule', 'personnel_department')
        .order_by('pk')
    )
    if lock:
        existing = existing.select_for_update(of=('self',))
    matches = defaultdict(list)
    for employee in existing:
        matches[employee.personnel_number].append(employee)
    homonyms = defaultdict(list)
    names = {_key(source['values'].get('full_name')) for source in draft['rows']}
    for employee in Employee.objects.only('full_name', 'personnel_number', 'birth_date').order_by('pk'):
        if (key := _key(employee.full_name)) in names:
            homonyms[key].append(employee)

    positions = _catalogue(PersonnelPosition.objects.prefetch_related('allowed_specializations'))
    departments = _catalogue(PersonnelDepartment.objects.all())
    schedules = _catalogue(WorkSchedule.objects.all())
    items = []
    for source in draft['rows']:
        line = str(source['line'])
        number = numbers[line]
        item = _item(
            source, number, matches[number], homonyms[_key(source['values'].get('full_name'))],
            duplicates, positions, departments, schedules,
        )
        employee = item['employee']
        item['approval'] = _digest([
            draft['id'], line, number, employee.pk if employee else None,
            employee.updated_at.isoformat() if employee else None,
            item['changes'], item['review'], [candidate.pk for candidate in item['candidates']],
        ])
        if line in skipped:
            item['status'] = 'skipped'
        elif item['status'] in {'created', 'updated'} and item['review'] and draft['confirmed'].get(line) != item['approval']:
            item['status'] = 'review'
        items.append(item)
    return items, _digest([
        (item['approval'], item['status'], item['reason'], item['notes'], sorted(
            (key, getattr(value, 'pk', str(value))) for key, value in item['fields'].items()
        )) for item in items
    ])


def save_preview(items, actor):
    employee_ids = []
    applied = Counter()
    for item in items:
        status = item['status']
        if status not in {'created', 'updated'}:
            continue
        if status == 'created':
            employee = Employee.objects.create(status=Employee.Status.ACTIVE, **item['fields'])
            action = OUP_ACTION_BULK_EMPLOYEE_CREATED
        else:
            employee = item['employee']
            for field, value in item['fields'].items():
                setattr(employee, field, value)
            employee.save(update_fields=[*item['fields'], 'updated_at'])
            action = OUP_ACTION_BULK_EMPLOYEE_UPDATED
        changes = '; '.join(f'{label}: {before} → {after}' for label, before, after in item['changes'])
        log_oup_action(
            actor, 'импорт из 1С', employee, action_code=action,
            old_value=changes if status == 'updated' else '',
            new_value=changes if status == 'created' else 'Изменения сохранены',
            comment=f"Выгрузка 1С, строка {item['line']}",
        )
        employee_ids.append(employee.pk)
        applied[status] += 1
    if employee_ids:
        bump_operational_state(
            'Employee:bulk_import', event_type='personnel_changed', object_type='Employee',
            payload={'action': 'bulk_import', 'employee_ids': employee_ids},
        )
    return applied

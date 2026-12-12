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

from .excavator_machine_access import personnel_only
from .models import Employee, PersonnelDepartment, PersonnelPosition, WorkSchedule
from .oup_services import employee_dismissal_blockers, log_oup_action
from .oup_undo import OUP_ACTION_BULK_EMPLOYEE_CREATED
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


def _report_staff_count(preamble):
    for row in preamble:
        if row and _key(row[0]) == 'всего сотрудников':
            values = [value for value in row[1:] if value is not None]
            if len(values) == 1 and _text(values[0]).isdecimal():
                return int(_text(values[0]))
    return None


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
                preamble = []
                for line, cells in enumerate(sheet.iter_rows(max_col=MAX_COLUMNS, max_row=50), 1):
                    columns = _header_columns(cells)
                    if columns:
                        sheets.append((sheet, line, columns, preamble))
                        break
                    preamble.append(tuple(cell.value for cell in cells))
            if len(sheets) != 1:
                raise ValidationError('Нужен один лист с колонками «Сотрудник» и «Табельный номер».')
            sheet, header, columns, preamble = sheets[0]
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
                    'bad_name': cells[columns['full_name']].data_type in {'f', 'e'}
                    or len(values['full_name']) > 255,
                })
            if not rows:
                raise ValidationError('В выгрузке нет строк сотрудников.')
            report_title = any(row and _key(row[0]) == 'штатные сотрудники' for row in preamble)
            declared_count = _report_staff_count(preamble)
            report_error = ''
            if not report_title or declared_count is None:
                report_error = 'Для сверки увольнений нужен отчёт 1С «Штатные сотрудники» с итогом «Всего сотрудников».'
            elif declared_count != len(rows):
                report_error = f'В отчёте указано {declared_count} сотрудников, в таблице прочитано {len(rows)} строк. Проверьте выгрузку.'
            return rows, report_error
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


def _position_and_department(values, positions, departments):
    position = positions.get(_key(values['position']))
    if position is None:
        raise ValidationError('Сверьте должность с действующим справочником должностей.')
    department = departments.get(_key(values['department']))
    if department is None:
        raise ValidationError('Сверьте подразделение с действующим справочником подразделений.')
    specialization = resolve_base_specialization(personnel_position=position, allow_unselected=True)
    return {
        'position': position.name, 'personnel_position': position, 'base_specialization': specialization,
        'work_category': legacy_work_category_for_specialization(specialization),
        'department': department.name, 'personnel_department': department,
    }


def _schedule(name, schedules):
    if not name:
        return {}
    match = SCHEDULE_PATTERN.fullmatch(name)
    schedule_name = match['name'] if match else name
    brigade = int(match['brigade']) if match else None
    schedule = schedules.get(_key(schedule_name))
    if not schedule or bool(schedule.brigade_count) != bool(brigade) or (brigade and brigade > schedule.brigade_count):
        raise ValidationError('Для новой карточки сверяйте график и номер бригады с кадровым справочником.')
    rotation = Employee.schedule_rotation_label(schedule, brigade)
    if len(rotation) > Employee._meta.get_field('rotation').max_length:
        raise ValidationError(Employee.SCHEDULE_TOO_LONG)
    return {'work_schedule': schedule, 'brigade_number': brigade, 'rotation': rotation}


def _verify_existing_identity(employee, values):
    if _key(employee.full_name) != _key(values['full_name']):
        raise ValidationError('Табельный номер уже занят, но ФИО в карточке и в файле различаются.')
    if employee.birth_date and values.get('birth_date'):
        try:
            birth = _date(values['birth_date'])
        except ValueError as error:
            raise ValidationError('Сверьте дату рождения в файле и в карточке.') from error
        if employee.birth_date != birth:
            raise ValidationError('Табельный номер совпадает, но даты рождения различаются.')


def _item(source, number, matched, homonyms, duplicates, positions, departments, schedules):
    values = source['values']
    employee = matched[0] if len(matched) == 1 else None
    item = {
        'line': source['line'], 'personnel_number': number, 'full_name': values.get('full_name', ''),
        'source_birth': values.get('birth_date', ''), 'source_department': values.get('department', ''),
        'source_position': values.get('position', ''), 'employee': employee,
        'candidates': matched if matched else homonyms[:5], 'details': [], 'review': [],
        'fields': {}, 'status': 'blocked', 'reason': '',
    }
    try:
        if not NUMBER_PATTERN.fullmatch(number):
            raise ValidationError('Укажите табельный номер цифрами.')
        if number in duplicates:
            raise ValidationError('Этот табельный номер повторяется в файле. Уточните номер или пропустите лишнюю строку.')
        if len(matched) > 1:
            raise ValidationError('В справочнике несколько карточек с этим номером. Проверьте их перед обновлением.')
        if not item['full_name']:
            raise ValidationError('В строке нет ФИО.')
        if employee:
            _verify_existing_identity(employee, values)
            item['status'] = 'existing'
            return item
        if source['invalid']:
            raise ValidationError('В кадровой колонке есть формула, ошибка Excel или слишком длинное значение.')
        if _key(values.get('state')) not in KNOWN_WORK_STATES:
            raise ValidationError(f'Кадровое состояние в файле «{values["state"]}» требует отдельной проверки.')
        if not all(values.get(field) for field in ('hired_at', 'position', 'department')):
            raise ValidationError('Для новой карточки укажите дату приёма, должность и подразделение.')
        fields = _basic_fields(values)
        birth = fields.get('birth_date')
        if birth and any(candidate.birth_date == birth for candidate in homonyms):
            raise ValidationError('В базе есть карточка с таким ФИО и датой рождения. Уточните её табельный номер.')
        if homonyms:
            item['review'].append('В базе есть тёзки. Сверьте даты рождения перед созданием новой карточки.')
        fields.update(_position_and_department(values, positions, departments))
        fields.update(_schedule(values.get('schedule'), schedules))
        fields['personnel_number'] = number
        for field in ('position', 'department', 'rotation'):
            if len(fields.get(field, '')) > Employee._meta.get_field(field).max_length:
                raise ValidationError('Название из кадрового справочника слишком длинное для карточки. Проверьте его перед загрузкой.')
    except ValidationError as error:
        item['reason'] = error.messages[0]
        return item

    item['fields'] = fields
    item['details'] = [
        (LABELS[field], _display(field, value))
        for field, value in fields.items() if field in LABELS
    ]
    item['status'] = 'created'
    return item


def _digest(data):
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _source_numbers(draft):
    return {
        str(source['line']): draft['numbers'].get(str(source['line']), source['values'].get('personnel_number', ''))
        for source in draft['rows']
    }


def build_preview(draft, *, lock=False):
    numbers = _source_numbers(draft)
    skipped = set(draft['skipped'])
    duplicates = {n for n, count in Counter(n for line, n in numbers.items() if line not in skipped).items() if count > 1}
    existing = (
        Employee.objects.filter(personnel_number__in=set(numbers.values()))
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
            item['details'], item['review'], [candidate.pk for candidate in item['candidates']],
        ])
        if line in skipped:
            item['status'] = 'skipped'
        elif item['status'] == 'created' and item['review'] and draft['confirmed'].get(line) != item['approval']:
            item['status'] = 'review'
        items.append(item)
    return items, _digest([
        (item['approval'], item['status'], item['reason'], sorted(
            (key, getattr(value, 'pk', str(value))) for key, value in item['fields'].items()
        )) for item in items
    ])


def build_dismissal_preview(draft, actor_id, *, lock=False):
    empty = {'error': '', 'stamp': '', 'rows': [], 'ready': [], 'kept': 0, 'blocked': 0}
    report_error = draft.get('report_error', 'Загрузите файл заново, чтобы сверить отсутствующих.')
    if report_error:
        return {**empty, 'error': report_error}
    numbers = list(_source_numbers(draft).values())
    if (
        len(set(numbers)) != len(numbers)
        or any(not NUMBER_PATTERN.fullmatch(number) for number in numbers)
        or any(row.get('bad_name') or not row['values'].get('full_name') for row in draft['rows'])
    ):
        return {**empty, 'error': 'Сверьте пропущенные или повторяющиеся табельные номера и ФИО в выгрузке.'}

    # Keep both the source and manually corrected number present. A correction prepared
    # on this screen must not turn its original holder into an automatic dismissal.
    present = set(numbers) | {source['values']['personnel_number'] for source in draft['rows'] if source['values'].get('personnel_number')}
    source_names = {_key(source['values']['full_name']) for source in draft['rows']}
    missing = (
        personnel_only(Employee.objects.filter(
            is_active=True, status=Employee.Status.ACTIVE, employment_type=Employee.EmploymentType.STAFF,
        ))
        .exclude(personnel_number__in=present)
        .order_by('full_name', 'pk')
    )
    if lock:
        # Keep records without numbers in the list of exceptions, too.
        # The same employee rows are locked again by the standard dismissal service.
        missing = missing.select_for_update(of=('self',))
    employees = list(missing)
    database_numbers = Counter(employee.personnel_number for employee in employees)
    kept_ids = set(draft.get('kept_employees', []))
    rows = []
    ready = []
    for employee in employees:
        number = employee.personnel_number
        reason = ''
        if employee.is_protected or employee.pk == actor_id:
            reason = 'Защищённая карточка или ваша учётная запись.'
        elif not NUMBER_PATTERN.fullmatch(number):
            reason = 'В карточке нет табельного номера из 1С.'
        elif database_numbers[number] > 1:
            reason = 'В справочнике несколько карточек с этим табельным номером.'
        elif _key(employee.full_name) in source_names:
            reason = 'В файле есть такое ФИО с другим номером. Сверьте карточку.'
        else:
            blockers = employee_dismissal_blockers(employee)
            if blockers:
                reason = ' '.join(f"{blocker['title']}. {blocker['detail']}" for blocker in blockers)
        status = 'kept' if employee.pk in kept_ids else 'blocked' if reason else 'ready'
        basis = ''
        if NUMBER_PATTERN.fullmatch(number):
            basis = f'Табельного номера {number} нет в полной выгрузке 1С «{draft["filename"]}».'
        row = {'employee': employee, 'reason': reason, 'status': status, 'basis': basis}
        rows.append(row)
        if status == 'ready':
            ready.append(row)
    stamp = _digest([draft['id'], [
        (row['employee'].pk, row['employee'].personnel_number, row['employee'].updated_at.isoformat(), row['reason'], row['status'])
        for row in rows
    ]])
    rows = sorted(rows, key=lambda row: ('ready', 'kept', 'blocked').index(row['status']))
    return {
        'error': '', 'stamp': stamp, 'rows': rows, 'ready': ready,
        'kept': sum(row['status'] == 'kept' for row in rows),
        'blocked': sum(row['status'] == 'blocked' for row in rows),
    }


def save_preview(items, actor):
    employee_ids = []
    for item in items:
        if item['status'] != 'created':
            continue
        employee = Employee.objects.create(status=Employee.Status.ACTIVE, **item['fields'])
        details = '; '.join(f'{label}: {value}' for label, value in item['details'])
        log_oup_action(
            actor, 'импорт из 1С', employee, action_code=OUP_ACTION_BULK_EMPLOYEE_CREATED,
            new_value=details, comment=f"Выгрузка 1С, строка {item['line']}",
        )
        employee_ids.append(employee.pk)
    if employee_ids:
        bump_operational_state(
            'Employee:bulk_import', event_type='personnel_changed', object_type='Employee',
            payload={'action': 'bulk_import', 'employee_ids': employee_ids},
        )
    return len(employee_ids)

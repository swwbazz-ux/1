"""Import and review an incoming watch's preparation list."""

from collections import Counter, defaultdict
from datetime import timedelta
from hashlib import sha256
from io import BytesIO

from django.core.exceptions import ValidationError
from openpyxl import load_workbook

from assignments.housing_crew import housing_crew_assignment_labels
from rotations.arrival_roster_parser import validate_xlsx_archive
from users.models import Employee, PersonnelPosition

from .current_housing_draft import CurrentHousingDraftStorage
from .current_housing_import import (
    _bed_for_row, _excel_conflicts, _housing_rooms, _name_key, _resolve_row_dates,
    _text, _workbook_end, parse_current_housing_workbook,
)
from .housing_preparation import SHIFT_LABELS, planned_work
from .models import PhysicalBed
from .preparation_people import WATCH_GROUPS
from .personnel_categories import employee_settlement_category


def preparation_import_storage(board):
    return CurrentHousingDraftStorage(board.pk, preparation=True)


def _arrival_rows(payload):
    validate_xlsx_archive(payload)
    try:
        book = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
    except Exception as error:
        raise ValidationError('Не удалось открыть список заезда. Выберите книгу .xlsx.') from error
    rows = []
    try:
        for sheet in book:
            if (sheet.max_row or 0) > 6000 or (sheet.max_column or 0) > 256:
                raise ValidationError('В списке заезда слишком много строк или колонок.')
            content = sheet.values
            for index, row in enumerate(content):
                labels = [_name_key(_text(value)).replace('.', '').replace(' ', '') for value in row]
                if 'фио' in labels or 'фиосотрудника' in labels:
                    report_column = labels.index('строкаотчетаабк') if 'строкаотчетаабк' in labels else None
                    name_column = next(i for i, label in enumerate(labels) if label in {'фио', 'фиосотрудника'})
                    number_column = next((i for i, label in enumerate(labels)
                                          if label in {'табномер', 'табельныйномер', 'табno', 'табельныйno'}), None)
                    position_column = next((i for i, label in enumerate(labels)
                                            if label in {'должность', 'профессия'}), None)
                    break
                if index == 14:
                    break
            else:
                continue
            if 'фио' not in labels and 'фиосотрудника' not in labels:
                continue
            for index, row in enumerate(content, start=index + 2):
                if index > 6000:
                    raise ValidationError('В списке заезда слишком много строк.')
                if report_column is not None and row[report_column] == 'Справочная':
                    continue
                name = _text(row[name_column])[:250]
                if len(_name_key(name).split()) < 2:
                    continue
                number = _text(row[number_column])[:64] if number_column is not None else ''
                position = _text(row[position_column])[:255] if position_column is not None else ''
                rows.append((name, number, position))
    finally:
        book.close()
    if not rows:
        raise ValidationError('В списке заезда не найдены жильцы. Проверьте столбец «ФИО».')
    return rows


def _previous_places(payload, filename, as_of):
    if not payload:
        return {}
    rows = parse_current_housing_workbook(payload)
    _excel_conflicts(rows, as_of, _workbook_end(filename, as_of))
    by_name = defaultdict(list)
    for row in rows:
        if row.name_key and row.status in ('', 'interwatch'):
            if row.interwatch:
                _resolve_row_dates(row, as_of)
            by_name[row.name_key].append(row)
    rooms = defaultdict(list)
    for room in _housing_rooms().select_related('dormitory'):
        rooms[int(room.dormitory.number), room.number].append(room)
    beds = {(bed.room_id, bed.block, bed.position): bed for bed in
            PhysicalBed.objects.filter(room_id__in=[room.pk for group in rooms.values() for room in group])}
    result = {}
    for key, group in by_name.items():
        preferred = [row for row in group if row.interwatch] or group
        result[key] = {}
        for row in preferred:
            room_options = rooms[row.building, row.room_number]
            room = room_options[0] if len(room_options) == 1 else None
            bed = _bed_for_row(room, row, beds) if room else None
            if not room_options:
                unavailable = 'Комната из Excel не найдена в жилфонде.'
            elif not room:
                unavailable = 'В жилфонде несколько комнат с этим номером.'
            elif not room.dormitory.is_active:
                unavailable = 'Общежитие отключено в жилфонде.'
            elif not room.is_transferred:
                unavailable = 'Комната не передана для расселения.'
            elif not bed:
                unavailable = 'Койка из Excel не найдена в этой комнате.'
            else:
                unavailable = ''
            code = '' if unavailable else bed.stable_id
            place = {'code': code, 'label': row.place, 'unavailable': unavailable,
                     'review': bool(row.other_room or row.review_notes or row.invalid_excel_dates),
                     'number': row.workbook_personnel_number}
            old = result[key].get(row.bed_key)
            if old:
                place['review'] |= old['review'] or bool(old['number'] and place['number'] and old['number'] != place['number'])
                place['number'] = place['number'] or old['number']
            result[key][row.bed_key] = place
    return {key: list(places.values()) for key, places in result.items()}


def build_preparation_import(*, arrivals, housing, filename, as_of):
    people = _arrival_rows(arrivals)
    places = _previous_places(housing, filename, as_of)
    directory = defaultdict(list)
    names = {_name_key(name) for name, _, _ in people}
    employees = Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE).values(
        'id', 'full_name', 'personnel_number', 'department', 'position',
        'personnel_department__name', 'personnel_position__name',
    )
    for person in employees.iterator():
        if (key := _name_key(person['full_name'])) in names:
            directory[key].append({
                'id': person['id'], 'name': person['full_name'], 'number': person['personnel_number'] or '',
                'position': _name_key(person['personnel_position__name'] or person['position']),
                'detail': ' · '.join(filter(None, (person['personnel_department__name'] or person['department'],
                                                    person['personnel_position__name'] or person['position']))),
            })

    repeated_names = Counter(_name_key(name) for name, _, _ in people)
    occurrences = Counter()
    seen_numbers = set()
    rows = []
    for name, number, position in people:
        name_key = _name_key(name)
        if number and (name_key, number) in seen_numbers:
            continue
        if number:
            seen_numbers.add((name_key, number))
        occurrences[name_key, number] += 1
        key = sha256(f'{name_key}|{number}|{occurrences[name_key, number]}'.encode()).hexdigest()[:32]
        suggestions = places.get(name_key, [])
        previous = suggestions[0] if len(suggestions) == 1 else None
        housing_number = previous['number'] if previous else ''
        same_tab = not (number and housing_number and number != housing_number)
        exact_number = number or (housing_number if same_tab else '')
        choices = directory[name_key]
        exact = [person for person in choices if person['number'] == exact_number] if exact_number else choices
        if exact_number and not exact:
            choices = []
        elif exact_number:
            choices = exact
        employee = exact[0] if len(exact) == 1 and (exact_number or repeated_names[name_key] == 1) else None
        if not same_tab:
            choices = [person for person in directory[name_key] if person['number'] in {number, housing_number}]
            employee = None
        verify_identity = not employee or not employee['number'] or (
            not exact_number and (not position or _name_key(position) != employee['position'])
        )
        reason = ''
        if not same_tab:
            reason = 'В двух файлах разные табельные номера.'
        elif not choices:
            reason = 'Карточка по данным Excel не найдена. Найдите сотрудника по табельному номеру.'
        elif not employee:
            reason = 'Уточните сотрудника по табельному номеру.'
        elif not suggestions:
            reason = 'Прежняя койка не указана.'
        elif len(suggestions) > 1:
            reason = 'В Excel указано несколько коек. Выберите место.'
        elif not previous['code']:
            reason = previous['unavailable']
        elif previous['review']:
            reason = 'К прежней койке есть противоречивая пометка в Excel.'
        elif not employee['number']:
            reason = 'В карточке сотрудника нет табельного номера. Подтвердите выбор вручную.'
        elif verify_identity:
            reason = 'Сверьте сотрудника. В списке нет табельного номера или должность отличается.'
        rows.append({
            'key': key, 'name': name, 'employee': employee, 'choices': choices,
            'excel_position': position, 'excel_number': number,
            'verify_identity': verify_identity,
            'reason': reason, 'places': suggestions, 'bed_id': previous['code'] if previous else '',
        })

    employee_counts = Counter(row['employee']['id'] for row in rows if row['employee'])
    bed_counts = Counter()
    for row in rows:
        bed_counts.update({place['code'] for place in row['places'] if place['code']})
    for row in rows:
        if row['reason']:
            continue
        if employee_counts[row['employee']['id']] > 1:
            row['reason'] = 'Сотрудник повторяется в списке. Проверьте строки перед расселением.'
        elif bed_counts[row['bed_id']] > 1:
            row['reason'] = 'Эту койку указали нескольким заезжающим.'
    return {'guided': True, 'rows': rows, 'entries': [], 'source_kind': 'next_excel'}


def _add_queue_profiles(board, rows, directory):
    """Resolve current directory data by the IDs already saved in this import."""
    ids = {person['id'] for row in rows for person in row['choices']}
    if not ids:
        return
    employees = {pk: directory[pk] for pk in ids if pk in directory}
    assignments = housing_crew_assignment_labels([board.pk])
    profiles = {}
    for pk, employee in employees.items():
        position = employee.personnel_position.name if employee.personnel_position_id else employee.position
        category = employee_settlement_category(employee)
        profiles[pk] = {
            'number': employee.personnel_number or '', 'name': employee.full_name,
            'position_label': position, 'department_label': employee.department_label, 'category': category or '',
            'category_label': PersonnelPosition.SettlementCategory(category).label if category else '',
            **planned_work(assignments.get((board.pk, pk), ())),
            'detail': ' · '.join(filter(None, (employee.department_label, position))),
        }
    for row in rows:
        for person in row['choices']:
            person.update(profiles.get(person['id'], {}))
        if person := row['employee']:
            profile = profiles.get(person['id'], {})
            if person['number'] != profile.get('number') or person['name'] != profile.get('name'):
                row['verify_identity'] = True
            row['employee'] = {**person, **profile}


def preparation_queue(board, draft=None):
    if not board:
        return None
    if draft is None:
        try:
            draft = preparation_import_storage(board).load()
        except OSError:
            return None
    if not draft or not draft.review.get('guided'):
        return None
    seats = {seat['employee']: code for code, seat in board.beds.items() if seat.get('employee')}
    linked_rows = {seat.get('arrival_key') for seat in board.beds.values()}
    excluded_keys = set(draft.review.get('excluded_keys', ()))
    # An upload can outlive employment. Keep the original file but never offer
    # a dismissed person a new bed when their previous bed is released.
    directory_ids = {person['id'] for row in draft.review['rows'] for person in row['choices']}
    directory = Employee.objects.select_related('personnel_position', 'personnel_department').in_bulk(directory_ids)
    dismissed = {pk for pk, employee in directory.items() if employee.status == Employee.Status.DISMISSED}
    rows, ready, excluded, placed = [], [], [], []
    for row in draft.review['rows']:
        if dismissed:
            if row['employee'] and row['employee']['id'] in dismissed:
                continue
            row = {**row, 'choices': [p for p in row['choices'] if p['id'] not in dismissed]}
        if row['key'] in excluded_keys:
            excluded.append(row)
            continue
        employee = row['employee']
        if row['key'] in linked_rows or (employee and employee['id'] in seats):
            placed.append(row)
            continue
        current = dict(row)
        # Older reviews didn't store the arrival file's number or job title.
        if 'verify_identity' not in row:
            current['verify_identity'] = not (employee and employee['number'] and any(
                place.get('number') == employee['number'] for place in row['places']
            ))
        if employee and not current['verify_identity'] and (
            board.arrival_decisions.get(str(employee['id']), {}).get('coming') is False
        ):
            cancelled = board.arrival_decisions[str(employee['id'])].get('housing_reason') == 'extension_cancelled'
            excluded.append({**current, 'deputy_declined': True, 'extension_cancelled': cancelled})
            continue
        current['choices'] = [
            {**person, 'assigned': person['id'] in seats} for person in row['choices']
        ]
        if not row['reason'] and row['bed_id'] in board.beds:
            current['reason'] = 'Прежняя койка занята в подготовительной карте.'
        if not current['reason']:
            ready.append({
                'employee_id': employee['id'], 'expected_name': employee['name'],
                'workbook_personnel_number': employee['number'], 'bed_id': row['bed_id'],
                'shift': '', 'arrival_key': row['key'],
            })
            current['reason'] = 'Прежняя койка готова к переносу.'
        rows.append(current)
    _add_queue_profiles(board, rows, directory)
    # Only verified identities can leave the import queue. Never auto-place a held row.
    held = []
    for row in rows:
        person = row['employee']
        if not person or row['verify_identity']:
            continue
        decision = board.arrival_decisions.get(str(person['id']), {})
        if decision.get('coming', True) is None:
            held.append(row)
        elif not decision:
            row['watch_groups'] = WATCH_GROUPS
    if held:
        held_keys = {row['key'] for row in held}
        rows = [row for row in rows if row['key'] not in held_keys]
        ready = [entry for entry in ready if entry['arrival_key'] not in held_keys]
    return {
        'held': held, 'placed': placed, 'rows': rows, 'ready': ready, 'excluded': excluded, 'revision': draft.revision,
        'total': len(rows) + len(held) + len(placed) + len(excluded),
        'remaining': len(rows), 'review_count': len(rows) - len(ready),
    }


def preparation_snapshot_date(board):
    return board.arrival_from - timedelta(days=1)

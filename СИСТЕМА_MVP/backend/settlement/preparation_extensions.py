"""Read the extension list for a preparation map without approving a watch extension."""

from collections import Counter, defaultdict
from datetime import date
from io import BytesIO
from itertools import islice
import re

from django.core.exceptions import ValidationError
from openpyxl import load_workbook

from core.production_time import production_work_date
from rotations.arrival_roster_parser import validate_xlsx_archive
from users.excavator_machine_access import personnel_only
from users.models import Employee

from .preparation_people import WATCH_GROUPS
from .current_housing_draft import CurrentHousingDraftStorage
from .current_housing_import import _date, _name_key, _short_date, _text


_DATE_TOKEN = r'(?<!\d)\d{1,2}\.\d{1,2}(?:\.\d{4}|\.\d{2})?(?!\d)'
_APPROVED = {'согласован', 'согласована', 'согласовано', 'одобрен', 'одобрено'}
_DECLINED = {'не согласован', 'не согласована', 'не согласовано', 'не сласован', 'отказ', 'отказано', 'отклонено'}


def preparation_extension_storage(board):
    return CurrentHousingDraftStorage(board.pk, extensions=True)


def _header_columns(row):
    labels = [re.sub(r'[\W_]+', '', _name_key(_text(value))) for value in row]
    aliases = {
        'name': {'фио', 'фиосотрудника'},
        'number': {'таб', 'табno', 'табномер', 'табельныйno', 'табельныйномер'},
        'period': {'датаокончанияпродления', 'датаокончания', 'окончаниепродления', 'продлениедо', 'периодпродления'},
        'approval': {'согласование', 'статуссогласования', 'решение'},
    }
    return {
        key: next((index for index, label in enumerate(labels) if label in choices), None)
        for key, choices in aliases.items()
    }


def _local_date(token, reference):
    if token.count('.') == 2:
        return _short_date(token, reference.year)
    nearby = [
        candidate
        for year in range(max(1, reference.year - 1), min(9999, reference.year + 1) + 1)
        if (candidate := _short_date(token, year))
    ]
    return min(nearby, key=lambda candidate: abs(candidate - reference), default=None)


def _extension_dates(value, reference):
    if end := _date(value):
        return None, end
    text = _name_key(_text(value))
    if date_range := re.fullmatch(rf'(?:продление\s+)?({_DATE_TOKEN})\s*[-–—]\s*({_DATE_TOKEN})', text):
        start = _local_date(date_range[1], reference)
        end = _local_date(date_range[2], max(reference, start) if start else reference)
        return (start, end) if start and end and start <= end else (None, None)
    if single := re.fullmatch(_DATE_TOKEN, text):
        return None, _local_date(single[0], reference)
    mentions = re.findall(_DATE_TOKEN, text)
    if len(mentions) == 1 and re.search(rf'\bдо\s+{_DATE_TOKEN}', text):
        return None, _local_date(mentions[0], reference)
    return None, None


def read_preparation_extensions(payload, arrival_from):
    validate_xlsx_archive(payload)
    try:
        book = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
    except Exception as error:
        raise ValidationError('Не удалось открыть список продлёнщиков. Выберите книгу .xlsx.') from error
    rows = []
    try:
        for sheet in book:
            if (sheet.max_row or 0) > 6000 or (sheet.max_column or 0) > 256:
                raise ValidationError('В списке продлёнщиков слишком много строк или колонок.')
            content = enumerate(sheet.values, 1)
            columns = None
            for _, row in islice(content, 15):
                candidate = _header_columns(row)
                if all(candidate[key] is not None for key in ('name', 'period', 'approval')):
                    columns = candidate
                    break
            if columns is None:
                continue
            for line, values in content:
                if line > 6000 or len(rows) >= 6000 or len(values) > 256:
                    raise ValidationError('В списке продлёнщиков слишком много строк или колонок.')
                fields = {
                    key: values[index] if index is not None and index < len(values) else None
                    for key, index in columns.items()
                }
                name = _text(fields['name'])[:250]
                has_extension_fields = any(fields[key] for key in ('number', 'period', 'approval'))
                if not name or (len(name.split()) < 2 and not has_extension_fields):
                    continue
                start, end = _extension_dates(fields['period'], arrival_from)
                rows.append({
                    'name': name, 'number': _text(fields['number'])[:64],
                    'approval': _text(fields['approval'])[:120], 'period': _text(fields['period'])[:240],
                    'start': start.isoformat() if start else '',
                    'end': end.isoformat() if end else '',
                    'sheet': sheet.title, 'line': line,
                })
    finally:
        book.close()
    if not rows:
        raise ValidationError('В файле нужны строки сотрудников и столбцы «ФИО», «Дата окончания продления» и «Согласование».')
    return rows


def _fits_name(employee_name, workbook_name, number_given):
    employee_parts = _name_key(employee_name).split()
    workbook_parts = _name_key(workbook_name).replace('.', ' ').split()
    if employee_parts == workbook_parts:
        return True
    return (
        number_given and len(employee_parts) >= len(workbook_parts) >= 2
        and employee_parts[0] == workbook_parts[0]
        and all(part == full or (len(part) == 1 and full.startswith(part))
                for part, full in zip(workbook_parts[1:], employee_parts[1:]))
    )


def preparation_extension_review(board, draft, arrivals):
    if not draft:
        return None
    directory = defaultdict(list)
    by_number = defaultdict(list)
    people = personnel_only(Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE)).values(
        'id', 'full_name', 'personnel_number', 'brigade_number',
    )
    for person in people.iterator():
        directory[_name_key(person['full_name'])].append(person)
        if person['personnel_number']:
            by_number[person['personnel_number'].strip()].append(person)

    rows = []
    for source in draft.review['extensions']:
        number, name = source['number'], source['name']
        if number:
            candidates = by_number[number]
            person = candidates[0] if len(candidates) == 1 and _fits_name(candidates[0]['full_name'], name, True) else None
        else:
            candidates = directory[_name_key(name)]
            person = candidates[0] if len(candidates) == 1 else None
        rows.append({**source, 'person': person})

    occurrences = Counter(row['person']['id'] for row in rows if row['person'])
    arriving = {
        row['employee']['id'] for row in arrivals.review.get('rows', []) if row['employee']
        and row['key'] not in arrivals.review.get('excluded_keys', ())
    } if arrivals and arrivals.review.get('guided') else set()
    placed = {seat['employee'] for seat in board.beds.values() if seat.get('employee')}
    # A replacement workbook must not silently undo an operator's decision.
    off_watch = {int(pk) for pk, decision in board.arrival_decisions.items()
                 if decision.get('housing_reason') == 'extension_cancelled' and decision['coming'] is False}
    grouped_rows = defaultdict(list)
    earliest = max(board.arrival_from, production_work_date())
    for index, row in enumerate(rows):
        approval = _name_key(row['approval']).rstrip('.')
        person = row['person']
        manual = row.get('manual_end')
        if manual and person and manual['employee'] == person['id']:
            row['end'] = manual['date']
            row['corrected'] = True
        status, reason = 'review', ''
        unique = bool(person and occurrences[person['id']] == 1)
        decision = board.arrival_decisions.get(str(person['id'])) if person else None
        if unique and decision and approval in _APPROVED:
            if decision['coming'] is True:
                row['cancel_hint'] = 'Заезд подтверждён в расстановке. Согласуйте отмену с замначальника.'
            elif decision['coming'] is None:
                label = WATCH_GROUPS.get(decision.get('housing_reason'), WATCH_GROUPS['defer'])
                row['cancel_hint'] = f'Сначала верните сотрудника из раздела «{label}» на карте заезда.'
        if person and person['id'] in off_watch:
            status, reason = 'off_watch', 'Продление отменено. Койка в плане не назначена.'
        elif decision and decision['coming'] is False:
            status, reason = 'declined', 'В расстановке отмечено «Не заезжает».'
        elif approval in _DECLINED:
            status, reason = 'declined', 'В файле указан отказ.'
        elif approval not in _APPROVED:
            reason = 'В Excel нет решения. После согласования внесите его в файл и нажмите «Заменить Excel».'
        elif not person:
            reason = 'Сверьте ФИО и табельный номер с карточкой ОУП. Исправьте строку в Excel и замените файл.'
        elif occurrences[person['id']] > 1:
            reason = 'Сотрудник указан несколько раз. Оставьте одну верную строку в Excel и замените файл.'
        elif person['id'] in arriving:
            reason = 'Сотрудник уже есть в списке заезда. Проверьте его на карте следующей вахты. Вторую койку выбирать не нужно.'
        elif not row['end']:
            status = 'dates'
        elif row['end'] < board.arrival_from.isoformat():
            reason = 'Продление заканчивается до начала заезда. Если срок верный, койка на эту вахту не нужна.'
        elif row['end'] < earliest.isoformat():
            reason = 'Срок продления истёк. Проверьте дату окончания в Excel.'
        elif person['id'] in placed:
            status, reason = 'placed', 'Место уже выбрано на подготовительной карте.'
        else:
            status, reason = 'ready', 'Можно учитывать при подборе койки.'
        if status == 'dates' or (row.get('corrected') and status in ('ready', 'placed')):
            row['date_field'] = f"end_{index}_{person['id']}"
        row.update(
            status=status, reason=reason,
            has_bed=bool(person and person['id'] in placed),
            can_cancel=unique and not decision and approval in _APPROVED,
            also_arriving=bool(person and person['id'] in arriving),
            listed=bool(unique and status not in ('off_watch', 'declined') and approval in _APPROVED
                        and (not row['end'] or row['end'] >= board.arrival_from.isoformat())),
            starts_on=date.fromisoformat(row['start']) if row['start'] else None,
            ends_on=date.fromisoformat(row['end']) if row['end'] else None,
        )
        grouped_rows[status].append(row)
    missing = off_watch.difference(occurrences)
    if missing:
        for person in Employee.objects.filter(pk__in=missing).values('id', 'full_name', 'personnel_number', 'brigade_number'):
            grouped_rows['off_watch'].append({
                'status': 'off_watch', 'person': person, 'name': person['full_name'],
                'reason': 'В новом файле сотрудника нет. Возврат снимет отметку о межвахте.',
            })
    groups = [
        {'status': status, 'label': label, 'rows': grouped_rows[status]}
        for status, label in (
            ('ready', 'Выбрать койку'), ('dates', 'Укажите дату окончания продления'),
            ('review', 'Проверьте данные в списке'),
            ('placed', 'Койки на следующую вахту назначены'), ('declined', 'Продление не согласовано'),
            ('off_watch', 'На межвахте'),
        )
        if status in grouped_rows
    ]
    return {
        'filename': draft.filename, 'rows': rows, 'groups': groups,
        'revision': draft.revision, 'earliest': earliest,
        'counts': {status: len(items) for status, items in grouped_rows.items()},
    }


def change_extension_status(board, draft, arrivals, data, access):
    """Caller holds the arrival file, extension file and draft board locks."""
    from assignments.models import CrewPlanSlot
    from django.db.models import Q
    from django.utils import timezone

    if not draft or data.get('revision') != draft.revision or data.get('board_revision') != str(board.revision):
        raise ValidationError('Список или план изменился. Обновите страницу и проверьте сотрудника.')
    review = preparation_extension_review(board, draft, arrivals)
    key = data.get('employee')
    restoring = data.get('action') == 'restore_extension'
    row = next((row for group in review['groups'] for row in group['rows']
                if row.get('person') and str(row['person']['id']) == key
                and (row['status'] == 'off_watch' if restoring else row.get('can_cancel'))), None)
    if not row:
        raise ValidationError('Проверьте сотрудника и статус продления. Список изменился.')
    pk = row['person']['id']
    name = row['person']['full_name']
    if restoring:
        del board.arrival_decisions[key]
        message = f'{name} — отметка о межвахте снята. Койка автоматически не назначается.'
    else:
        if CrewPlanSlot.objects.filter(plan__housing_preparation=board).filter(
            Q(employee_id=pk) | Q(secondary_employee_id=pk) | Q(reported_employee_id=pk)
        ).exists():
            raise ValidationError('Сотрудник назначен на технику. Сначала снимите его с техники в плане заезда.')
        board.arrival_decisions[key] = {
            'coming': False, 'housing_reason': 'extension_cancelled',
            'actor': access.pk, 'at': timezone.now().isoformat(),
        }
        board.beds = {code: seat for code, seat in board.beds.items() if seat.get('employee') != pk}
        message = f'{name} — на межвахте.' + (' Койка в плане освобождена.' if row['has_bed'] else '')
    board.revision += 1
    board.save(update_fields=['arrival_decisions', 'beds', 'revision'])
    return message


def update_extension_dates(board, draft, arrivals, data):
    """Apply only explicit dates to the reviewed workbook, never to occupancy."""
    if not draft or data.get('revision') != draft.revision:
        raise ValidationError('Список изменился. Проверьте новые данные и снова укажите даты.')
    review = preparation_extension_review(board, draft, arrivals)
    fields = {row['date_field']: index for index, row in enumerate(review['rows']) if 'date_field' in row}
    sources = list(draft.review['extensions'])
    ready = placed = 0
    for key, value in data.items():
        if not key.startswith('end_') or not value:
            continue
        if key not in fields:
            raise ValidationError('Строка изменилась. Сверьте сотрудника и его статус в списке.')
        index = fields[key]
        row = review['rows'][index]
        try:
            end = date.fromisoformat(value)
        except ValueError:
            raise ValidationError(f"{row['name']} — выберите дату окончания в календаре.")
        if end < review['earliest']:
            raise ValidationError(f"{row['name']} — выберите дату не раньше {review['earliest']:%d.%m.%Y}.")
        sources[index] = {**sources[index], 'manual_end': {'employee': row['person']['id'], 'date': end.isoformat()}}
        if row['has_bed']:
            placed += 1
        else:
            ready += 1
    if not (ready or placed):
        raise ValidationError('Укажите дату окончания хотя бы у одного сотрудника.')
    return draft.with_review({**draft.review, 'extensions': sources}), ready, placed

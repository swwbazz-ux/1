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

from .models import PhysicalBed
from .preparation_people import PREPARATION_EXCLUDED_MESSAGE, WATCH_GROUPS, excluded_arrival_ids
from .current_housing_draft import CurrentHousingDraft, CurrentHousingDraftStorage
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
    by_id = {}
    people = personnel_only(Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE)).values(
        'id', 'full_name', 'personnel_number', 'brigade_number', 'position', 'personnel_position__name',
    )
    for person in people.iterator():
        by_id[person['id']] = person
        directory[_name_key(person['full_name'])].append(person)
        if person['personnel_number']:
            by_number[person['personnel_number'].strip()].append(person)

    rows = []
    for source in draft.review['extensions']:
        number, name = source['number'], source['name']
        if source.get('linked_employee'):
            person = by_id.get(source['linked_employee'])
        elif number:
            candidates = by_number[number]
            person = candidates[0] if len(candidates) == 1 and _fits_name(candidates[0]['full_name'], name, True) else None
        else:
            candidates = directory[_name_key(name)]
            person = candidates[0] if len(candidates) == 1 else None
        rows.append({**source, 'person': person})

    removed = draft.review.get('removed_rows', {})
    occurrences = Counter(row['person']['id'] for index, row in enumerate(rows)
                          if row['person'] and not row.get('ignored') and str(index) not in removed)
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
        override = row.get('override')
        if override and person and override['employee'] == person['id']:
            approval = override['approval']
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
        if str(index) in removed:
            status = 'removed'
        elif row.get('ignored'):
            status, reason = 'ignored', 'Повтор не учитывается.'
        elif person and person['id'] in off_watch:
            status, reason = 'off_watch', 'Продление отменено. Койка в плане не назначена.'
        elif decision and decision['coming'] is False:
            status, reason = 'declined', 'В расстановке отмечено «Не заезжает».'
        elif approval in _DECLINED:
            status, reason = 'declined', 'Продление не согласовано.'
        elif approval not in _APPROVED:
            reason = 'Когда получите решение, укажите его через «Изменить».'
        elif not person:
            reason = 'Сверьте ФИО и табельный номер с карточкой ОУП. Выберите сотрудника через «Изменить».'
        elif occurrences[person['id']] > 1:
            reason = 'Сотрудник указан несколько раз. Откройте лишнюю строку и нажмите «Убрать повтор».'
        # A manually added employee is already identified by their directory ID.
        # The arrival queue also checks that ID before offering another bed.
        elif person['id'] in arriving and not row.get('added_by'):
            reason = 'Сотрудник уже есть в списке заезда. Проверьте его на карте следующей вахты. Вторую койку выбирать не нужно.'
        elif not row['end']:
            status = 'dates'
        elif row['end'] < board.arrival_from.isoformat():
            reason = 'Продление заканчивается до начала заезда. Если срок верный, койка на эту вахту не нужна.'
        elif row['end'] < earliest.isoformat():
            reason = 'Срок продления истёк. Укажите новую дату или отправьте сотрудника на межвахту.'
        elif person['id'] in placed:
            status, reason = 'placed', 'Место уже выбрано на подготовительной карте.'
        else:
            status, reason = 'ready', 'Можно учитывать при подборе койки.'
        if status == 'dates' or (row.get('corrected') and status in ('ready', 'placed')):
            row['date_field'] = f"end_{index}_{person['id']}"
        row.update(
            status=status, reason=reason,
            has_bed=bool(person and person['id'] in placed),
            index=index, duplicate=bool(person and occurrences[person['id']] > 1),
            decision_code='stay' if approval in _APPROVED else 'refused' if approval in _DECLINED else 'pending',
            locked=bool(decision and decision['coming'] is False),
            can_cancel=unique and not decision and approval in _APPROVED and status not in ('ignored', 'removed'),
            also_arriving=bool(person and person['id'] in arriving),
            listed=bool(unique and status not in ('off_watch', 'declined', 'ignored', 'removed') and approval in _APPROVED
                        and (not row['end'] or row['end'] >= board.arrival_from.isoformat())),
            starts_on=date.fromisoformat(row['start']) if row['start'] else None,
            ends_on=date.fromisoformat(row['end']) if row['end'] else None,
        )
        grouped_rows[status].append(row)
    missing = off_watch.difference(row['person']['id'] for row in rows if row['person'] and not row.get('ignored'))
    if missing:
        for person in Employee.objects.filter(pk__in=missing).values('id', 'full_name', 'personnel_number', 'brigade_number'):
            key = f"away-{person['id']}"
            status = 'removed' if key in removed else 'off_watch'
            grouped_rows[status].append({
                'status': status, 'index': key, 'person': person, 'name': person['full_name'], 'number': '',
                'reason': 'В новом файле сотрудника нет. Возврат снимет отметку о межвахте.',
            })
    groups = [
        {'status': status, 'label': label, 'rows': grouped_rows[status]}
        for status, label in (
            ('ready', 'Выбрать койку'), ('dates', 'Укажите дату окончания продления'),
            ('review', 'Проверьте данные в списке'),
            ('placed', 'Койки на следующую вахту назначены'), ('declined', 'Продление не согласовано'),
            ('off_watch', 'На межвахте'), ('ignored', 'Убраны повторы'), ('removed', 'Удалённые'),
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
    if 'board_revision' in data and data['board_revision'] != str(board.revision):
        raise ValidationError('План изменился. Обновите список и проверьте даты.')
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
        earliest = max(review['earliest'], row['starts_on'] or review['earliest'])
        if end < earliest:
            raise ValidationError(f"{row['name']} — выберите дату не раньше {earliest:%d.%m.%Y}.")
        sources[index] = {**sources[index], 'manual_end': {'employee': row['person']['id'], 'date': end.isoformat()}}
        if row['has_bed']:
            placed += 1
        else:
            ready += 1
    if not (ready or placed):
        raise ValidationError('Укажите дату окончания хотя бы у одного сотрудника.')
    return draft.with_review({**draft.review, 'extensions': sources}), ready, placed


def extension_window(board):
    start = board.arrival_from
    return {
        'watch_end': date(start.year + (start.month == 12), start.month % 12 + 1, 14),
        'earliest': max(start, production_work_date()),
    }


def extension_candidate_error(board, review, excluded, *, pk, name, number, linking=False):
    """Shared by the picker and the locked write. An outgoing employee may stay on this watch."""
    number = (number or '').strip()
    matches = {
        row['status'] for row in (review['rows'] if review else ())
        if (row['person'] and row['person']['id'] == pk)
        or (not linking and not row['person'] and ((number and row['number'] == number)
            or (not row['number'] and _name_key(row['name']) == _name_key(name))))
    }
    if matches - {'removed', 'ignored', 'off_watch'}:
        return 'Сотрудник уже в списке. Найдите его по фамилии или табельному номеру.'
    if 'removed' in matches:
        return 'Сотрудник в разделе «Удалённые». Нажмите там «Вернуть в список».'
    decision = board.arrival_decisions.get(str(pk))
    if decision and decision.get('coming') is not True:
        reason = decision.get('housing_reason')
        if reason == 'extension_cancelled':
            return 'Сотрудник на межвахте. Нажмите «Вернуть с межвахты» в его строке.'
        label = WATCH_GROUPS.get(reason, 'Заезд не подтверждён' if decision.get('coming') is None else 'Не заезжает')
        return f'На карте заезда стоит отметка «{label}». Сначала уточните решение о заезде.'
    return PREPARATION_EXCLUDED_MESSAGE if pk in excluded else ''


def _extension_employee(board, review, arrivals, data, *, linking=False):
    raw = data.get('linked_employee' if linking else 'employee', '')
    if not re.fullmatch(r'[1-9][0-9]{0,18}', raw) or int(raw) >= 2**63:
        raise ValidationError('Выберите сотрудника из справочника.')
    employee = personnel_only(Employee.objects.filter(pk=int(raw), is_active=True, status=Employee.Status.ACTIVE)).first()
    if not employee:
        raise ValidationError('В справочнике нет такого действующего сотрудника.')
    reason = extension_candidate_error(
        board, review, excluded_arrival_ids(arrivals), pk=employee.pk, name=employee.full_name,
        number=employee.personnel_number, linking=linking,
    )
    if reason:
        raise ValidationError(reason)
    return employee


def add_extension_row(board, draft, arrivals, data, access):
    """Append a verified employee to this board's private roster under the existing locks."""
    if data.get('revision') != (draft.revision if draft else '') or data.get('board_revision') != str(board.revision):
        raise ValidationError('Список или план изменился. Обновите страницу.')
    if not draft:
        draft = CurrentHousingDraft.from_workbook('', b'', board.arrival_from).with_review({'extensions': []})
    review = preparation_extension_review(board, draft, arrivals)
    employee = _extension_employee(board, review, arrivals, data)
    if data.get('confirmed') != 'yes':
        raise ValidationError('Подтвердите, что продление согласовано.')
    try:
        end = date.fromisoformat(data.get('end', ''))
    except ValueError:
        raise ValidationError('Выберите дату или нажмите «На всю вахту».')
    if end < review['earliest']:
        raise ValidationError(f"Выберите дату не раньше {review['earliest']:%d.%m.%Y}.")
    entry = {
        'name': employee.full_name, 'number': (employee.personnel_number or '').strip(),
        'linked_employee': employee.pk, 'added_by': access.pk,
        'approval': 'согласован', 'start': '', 'end': end.isoformat(), 'period': '', 'sheet': '', 'line': '',
    }
    return draft.with_review({**draft.review, 'extensions': [*draft.review['extensions'], entry]})


def extension_list(board, draft, arrivals):
    """One roster for the clerk. Keep display-only bed lookups off the map request."""
    review = preparation_extension_review(board, draft, arrivals)
    if not review:
        return None
    seats = {seat['employee']: code for code, seat in board.beds.items() if seat.get('employee')}
    beds = {bed.stable_id: bed for bed in PhysicalBed.objects.filter(
        stable_id__in=seats.values()).select_related('room__dormitory')}
    items = [row for group in review['groups'] for row in group['rows']]
    watch_end = extension_window(board)['watch_end']
    review['watch_end'] = watch_end
    for row in items:
        person = row.get('person') or {}
        bed = beds.get(seats.get(person.get('id')))
        status = row['status']
        if bed and status != 'ignored':
            row['bed_code'] = bed.stable_id
            row['bed_label'] = f'КИС-{bed.room.dormitory.number} · {bed.room.number}{bed.get_block_display()}-{bed.position}'
        row['job'] = person.get('personnel_position__name') or person.get('position') or ''
        if _name_key(row['job']) == 'водитель автомобиля, занятый на транспортировании горной массы в технологическом процессе':
            row['short_job'] = 'Водитель · перевозка горной массы'
        if status == 'removed':
            row.update(label='Удалён', flags=['removed'], can_edit=False, can_link=False)
            continue
        if status == 'off_watch':
            label = 'На межвахте'
        elif status == 'ignored':
            label = 'Повтор убран'
        elif not person:
            label = 'Найти сотрудника'
        elif row['duplicate']:
            label = 'Повтор в списке'
        elif row['locked']:
            label = 'Не заезжает'
        elif status == 'declined':
            label = 'Не согласовано'
        elif row['decision_code'] == 'pending':
            label = 'Ждём решения'
        elif row['ends_on'] and row['ends_on'] < review['earliest']:
            label = 'Срок истёк'
        else:
            label = 'Остаётся'
        row['label'] = label
        period = row.get('period', '')
        row['period_display'] = re.sub(r'^(\d{4})-(\d{2})-(\d{2}) 00:00:00$', r'\3.\2.\1', period)
        row['can_edit'] = bool(person and not row.get('duplicate') and not row.get('locked') and status not in ('ignored', 'off_watch'))
        row['can_link'] = status not in ('off_watch', 'ignored') and not row.get('locked') and (
            not person or row.get('duplicate') or not (row.get('has_bed') or row.get('also_arriving')))
        row['can_full_watch'] = (
            row['can_edit'] and row['decision_code'] == 'stay' and status in ('dates', 'ready', 'placed', 'review')
            and watch_end >= max(review['earliest'], row.get('starts_on') or review['earliest'])
            and row['ends_on'] != watch_end
        )
        flag = {'ready': 'bed', 'dates': 'date', 'review': 'review', 'off_watch': 'away'}.get(status)
        if status not in ('ignored', 'off_watch') and (not person or row.get('duplicate')):
            flag = 'review'
        row['flags'] = [flag] if flag else []
    review['items'] = sorted(items, key=lambda row: _name_key((row.get('person') or {}).get('full_name') or row['name']))
    counts = Counter(flag for row in items for flag in row['flags'])
    review['filters'] = [('all', 'В списке', len(items) - counts['removed'])] + [
        (code, title, counts[code]) for code, title in (
            ('bed', 'Выбрать койку'), ('date', 'Без даты'), ('review', 'Проверить'), ('away', 'На межвахте'), ('removed', 'Удалённые'),
        )
    ]
    return review


def edit_extension_row(board, draft, arrivals, data, access):
    """Only change this plan's private review, never the personnel directory or the source workbook."""
    if not draft or data.get('revision') != draft.revision or data.get('board_revision') != str(board.revision):
        raise ValidationError('Список или план изменился. Обновите страницу.')
    review = extension_list(board, draft, arrivals)
    row = next((r for r in review['items'] if str(r['index']) == data.get('index')), None)
    if not row or str((row['person'] or {}).get('id', '')) != data.get('employee', ''):
        raise ValidationError('Строка изменилась. Обновите список.')
    action = data.get('action')
    if action in ('remove_extension', 'recover_extension'):
        removed = dict(draft.review.get('removed_rows', {}))
        key = str(row['index'])
        if action == 'remove_extension' and key not in removed:
            removed[key] = access.pk
        elif action == 'recover_extension' and key in removed:
            del removed[key]
        else:
            raise ValidationError('Строка изменилась. Обновите список.')
        return draft.with_review({**draft.review, 'removed_rows': removed})
    if row['status'] in ('removed', 'off_watch'):
        raise ValidationError('Сначала верните сотрудника в список продлёнщиков.')
    sources = list(draft.review['extensions'])
    item = sources[row['index']].copy()
    if action == 'link_extension' and row['can_link']:
        item['linked_employee'] = _extension_employee(board, review, arrivals, data, linking=True).pk
        item.pop('override', None)
        item.pop('manual_end', None)
    elif action == 'ignore_extension' and row['duplicate'] and row['status'] != 'off_watch' and not row.get('ignored'):
        item['ignored'] = True
    elif action == 'unignore_extension' and row.get('ignored'):
        item.pop('ignored')
    elif action == 'full_watch_extension' and row['can_full_watch']:
        item['manual_end'] = {'employee': row['person']['id'], 'date': review['watch_end'].isoformat()}
    elif action == 'edit_extension' and row['can_edit']:
        choice = data.get('choice')
        if choice not in ('stay', 'refused', 'pending'):
            raise ValidationError('Выберите решение о продлении.')
        if choice != 'stay' and row['has_bed'] and choice != row['decision_code']:
            raise ValidationError('Койка уже назначена. Если человек уезжает, нажмите «На межвахту».')
        if choice == 'stay' and row['decision_code'] != 'stay' and data.get('confirmed') != 'yes':
            raise ValidationError('Подтвердите, что продление согласовано.')
        pk = row['person']['id']
        item['override'] = {'employee': pk, 'approval': {'stay': 'согласован', 'pending': '', 'refused': 'отказ'}[choice]}
        if choice == 'stay':
            value = data.get('end', '')
            if value:
                try:
                    end = date.fromisoformat(value)
                except ValueError:
                    raise ValidationError('Проверьте дату окончания.')
                earliest = max(review['earliest'], row['starts_on'] or review['earliest'])
                if end < earliest:
                    raise ValidationError(f'Выберите дату не раньше {earliest:%d.%m.%Y}.')
                value = end.isoformat()
            item['manual_end'] = {'employee': pk, 'date': value}
    else:
        raise ValidationError('Статус изменился. Проверьте сотрудника.')
    item['edited_by'] = access.pk
    sources[row['index']] = item
    return draft.with_review({**draft.review, 'extensions': sources})

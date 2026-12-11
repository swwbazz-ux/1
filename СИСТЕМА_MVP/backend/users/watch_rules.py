"""Датированные правила распределения графиков и бригад между двумя вахтами."""
from copy import deepcopy
from datetime import date, datetime
import json

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.transaction import TransactionManagementError
from django.db.models import F, Q, Subquery
from django.utils import timezone

from .models import AdminActionLog, Employee, EmployeeAccess, WatchRuleState, WatchRuleVersion, WorkSchedule
from .schedule_watches import SCHEDULE_DESIGNATIONS, SEAT_BY_BRIGADE


def _day(value):
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValidationError('Выберите календарную дату действия правил.')
    return value


def _matrix(stored):
    if stored is None:
        return deepcopy(SEAT_BY_BRIGADE)
    return {code: {int(brigade): seat for brigade, seat in cells.items()} for code, cells in stored.items()}


def watch_rules_on(day):
    stored = WatchRuleVersion.objects.filter(effective_from__lte=_day(day)).values_list('rules', flat=True).first()
    return _matrix(stored)


def lock_watch_rules_for_placement():
    """Keep the rules stable through a placement write, allowing other placement writers."""
    if not connection.in_atomic_block:
        raise TransactionManagementError('Проверка правил расстановки требует открытой транзакции.')
    if connection.vendor == 'postgresql':
        table = connection.ops.quote_name(WatchRuleState._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(f'SELECT revision FROM {table} WHERE key = %s FOR SHARE', [1])
            if cursor.fetchone() is None:
                raise ValidationError('Не найдена версия правил вахт. Проверьте миграции справочника.')


def watch_rules_for_dates(days):
    days = sorted({_day(day) for day in days})
    if not days:
        return {}
    prior = WatchRuleVersion.objects.filter(effective_from__lt=days[0]).values('effective_from')[:1]
    versions = iter(WatchRuleVersion.objects.filter(
        Q(effective_from__range=(days[0], days[-1])) | Q(effective_from=Subquery(prior)),
    ).order_by('effective_from').values_list('effective_from', 'rules'))
    result = {}
    current = None
    upcoming = next(versions, None)
    for day in days:
        while upcoming and upcoming[0] <= day:
            current = upcoming[1]
            upcoming = next(versions, None)
        result[day] = _matrix(current)
    return result


def watch_seat_for(rules, code, brigade):
    cells = rules.get(code, {})
    if 0 in cells:
        return cells[0]
    if type(brigade) is int:
        return cells.get(brigade, '')
    if isinstance(brigade, str) and brigade in ('1', '2', '3', '4'):
        return cells.get(int(brigade), '')
    return ''


def _editable_schedules():
    # Older databases may still store the /1 designations only in 1C text.
    # An explicitly archived catalogue row stays hidden and its stored rules survive.
    catalogue = list(WorkSchedule.objects.order_by('name', 'code').values('code', 'name', 'brigade_count', 'is_active'))
    known_codes = {item['code'] for item in catalogue}
    schedules = [{k: item[k] for k in ('code', 'name', 'brigade_count')} for item in catalogue if item['is_active']]
    schedules.extend({'code': code, 'name': SCHEDULE_DESIGNATIONS[code], 'brigade_count': max(cells)}
                     for code, cells in SEAT_BY_BRIGADE.items() if code not in known_codes)
    return sorted(schedules, key=lambda item: (item['name'].casefold(), item['code']))


def watch_rule_editor(day):
    _day(day)
    revision = WatchRuleState.objects.filter(pk=1).values_list('revision', flat=True).first() or 0
    versions = WatchRuleVersion.objects
    current = versions.filter(effective_from__lte=day).values_list('effective_from', 'rules').first()
    upcoming = versions.filter(effective_from__gt=day).order_by('effective_from').values_list('effective_from', flat=True).first()
    return {
        'rules': _matrix(current[1] if current else None), 'revision': str(revision),
        'effective_from': current[0] if current else None, 'next_effective_from': upcoming,
        'schedules': _editable_schedules(),
    }


def _validated_edits(matrix, changes, schedules):
    if not isinstance(changes, dict):
        raise ValidationError('Передайте изменения по выбранным графикам.')
    counts = {schedule['code']: schedule['brigade_count'] for schedule in schedules}
    edits_by_code = {}
    for code, edits in changes.items():
        if code not in counts:
            raise ValidationError('График недоступен. Обновите список.')
        if edits is None:
            edits_by_code[code] = {'set': {}}
            continue
        if not isinstance(edits, dict):
            raise ValidationError('Проверьте назначение графика.')
        normalized = {}
        for key, seat in edits.items():
            if type(key) not in (int, str) or str(key) not in ('0', '1', '2', '3', '4'):
                raise ValidationError('Недопустимый номер бригады.')
            brigade = int(key)
            if brigade > counts[code] or brigade in normalized or seat not in ('a', 'b', ''):
                raise ValidationError('Проверьте номер бригады и выбранную вахту.')
            normalized[brigade] = seat
        if normalized.get(0):
            if len(normalized) != 1:
                raise ValidationError('Для всего графика выберите одну вахту.')
            edits_by_code[code] = {'set': normalized}
            continue
        if 0 in matrix.get(code, {}):
            if 0 not in normalized:
                raise ValidationError('Сначала переключите весь график на распределение по бригадам.')
            edits_by_code[code] = {'set': {key: seat for key, seat in normalized.items() if key and seat}}
        else:
            normalized.pop(0, None)
            if normalized:
                edits_by_code[code] = {'patch': normalized, 'count': counts[code]}
    return edits_by_code


def _replay(base, overrides):
    matrix = deepcopy(base)
    for code, edit in overrides.items():
        if 'set' in edit:
            cells = {int(key): value for key, value in edit['set'].items()}
        else:
            cells = matrix.get(code, {})
            if 0 in cells:
                # This date explicitly changes one brigade. Other numbered brigades
                # inherit the whole-schedule assignment introduced on an earlier date.
                cells = {number: cells[0] for number in range(1, edit['count'] + 1)}
            for key, value in edit['patch'].items():
                if value:
                    cells[int(key)] = value
                else:
                    cells.pop(int(key), None)
        if cells:
            matrix[code] = cells
        else:
            matrix.pop(code, None)
    return matrix


def _merge_edits(existing, edits, updated):
    combined = {**existing}
    for code, edit in edits.items():
        previous = existing.get(code, {})
        if 'set' in edit or not previous:
            combined[code] = edit
        elif 'set' in previous:
            combined[code] = {'set': updated.get(code, {})}
        else:
            patch = {int(key): seat for key, seat in previous['patch'].items()}
            combined[code] = {'patch': {**patch, **edit['patch']}, 'count': edit['count']}
    return combined


def _snapshot_edits(before, after):
    """Recover the independent edits if a full snapshot was loaded without editing metadata."""
    result = {}
    for code in before.keys() | after.keys():
        old, new = before.get(code, {}), after.get(code, {})
        if old == new:
            continue
        if 0 in old or 0 in new:
            result[code] = {'set': new}
        else:
            numbers = old.keys() | new.keys()
            result[code] = {'patch': {n: new.get(n, '') for n in numbers if old.get(n) != new.get(n)},
                            'count': max(numbers)}
    return result


def _revision_number(value):
    text = str(value)
    if len(text) <= 19 and text.isascii() and text.isdigit() and int(text) < 2**63:
        return int(text)
    return None


@transaction.atomic
def save_watch_rules(*, effective_from, changes, expected_revision, actor_access_id):
    _day(effective_from)
    revision = _revision_number(expected_revision)
    # The first SQL statement claims the same row for every effective date, including
    # the first configured date. It also serializes SQLite writers before any reads.
    head = WatchRuleState.objects.filter(pk=1, revision=revision)
    if revision is None or not head.update(revision=F('revision')):
        raise ValidationError('Правила вахт изменились. Обновите страницу.', code='stale_watch_rules')
    if effective_from < timezone.localdate():
        raise ValidationError('Прошедшие даты доступны только для просмотра.')
    actor = EmployeeAccess.objects.select_for_update().filter(
        pk=actor_access_id, status=EmployeeAccess.Status.ACTIVATED, is_active=True,
        role__code='admin', role__is_active=True, employee__status=Employee.Status.ACTIVE, employee__is_active=True,
    ).first()
    if not actor:
        raise ValidationError('Изменять правила вахт может системный администратор.')
    previous = watch_rules_on(effective_from)
    edits = _validated_edits(previous, changes, _editable_schedules())
    updated = _replay(previous, edits)
    if updated == previous:
        return False
    existing = WatchRuleVersion.objects.filter(pk=effective_from).values_list('overrides', flat=True).first()
    if existing == {}:
        prior = WatchRuleVersion.objects.filter(pk__lt=effective_from).values_list('rules', flat=True).first()
        existing = _snapshot_edits(_matrix(prior), previous)
    WatchRuleVersion.objects.update_or_create(effective_from=effective_from, defaults={
        'rules': updated, 'overrides': _merge_edits(existing or {}, edits, updated), 'updated_by_id': actor.employee_id,
    })
    inherited = updated
    old_inherited = previous
    refreshed = []
    for later in WatchRuleVersion.objects.filter(effective_from__gt=effective_from).order_by('effective_from'):
        old_rules = _matrix(later.rules)
        overrides = later.overrides or _snapshot_edits(old_inherited, old_rules)
        inherited = _replay(inherited, overrides)
        if old_rules != inherited or overrides != later.overrides:
            # Preserve the author and timestamp of the decision on that date.
            later.rules = inherited
            later.overrides = overrides
            refreshed.append(later)
        old_inherited = old_rules
    WatchRuleVersion.objects.bulk_update(refreshed, ['rules', 'overrides'])
    AdminActionLog.objects.create(
        actor_id=actor.employee_id, action='Изменены правила вахт', action_code='watch_rules_changed',
        object_type='WatchRuleVersion', object_id=effective_from.isoformat(), object_repr=f'Правила с {effective_from:%d.%m.%Y}',
        old_value=json.dumps(previous, ensure_ascii=False, sort_keys=True),
        new_value=json.dumps(updated, ensure_ascii=False, sort_keys=True),
    )
    head.update(revision=F('revision') + 1)
    return True

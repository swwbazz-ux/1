from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db.models import Exists, F, OuterRef, Q

from core.production_time import production_work_date

from users.models import Employee

from .models import EmployeeWatchShiftChange, ShiftType, WatchPeriod


WORK_SHIFT_LABELS = {ShiftType.DAY: 'День', ShiftType.NIGHT: 'Ночь'}
EMPLOYEE_SHIFT_STATUSES = (Employee.Status.ACTIVE, Employee.Status.NOT_ACTIVATED)


def _current_periods(work_date):
    return WatchPeriod.objects.filter(
        is_active=True, starts_on__lte=work_date, ends_on__gte=work_date,
    )


def _watch_choices(employee, work_date, occupancy, *, lock=False):
    if not employee.is_active or employee.status not in EMPLOYEE_SHIFT_STATUSES:
        return [], None, 'Не удалось изменить смену. Сотрудник неактивен в справочнике.'

    periods = _current_periods(work_date).filter(
        Q(watch_composition__is_active=True) | Q(watch_composition__isnull=True),
    ).order_by('ends_on', 'pk')
    if lock:
        periods = periods.select_for_update(of=('self',))
    assigned = list(periods.filter(watch_composition_id=employee.watch_composition_id)) if employee.watch_composition_id else []
    if len(assigned) == 1:
        return assigned, assigned[0], ''
    if occupancy is None:
        return [], None, 'У сотрудника нет однозначной текущей вахты и действующего заселения.'

    candidates = assigned or list(periods)
    if not candidates:
        return [], None, 'В календаре нет действующей вахты. Попросите табельщика открыть календарный период.'
    if len(candidates) == 1:
        return candidates, candidates[0], ''
    if linked := next((period for period in candidates if period.pk == occupancy.watch_period_id), None):
        return candidates, linked, ''
    if occupancy.ends_at:
        last_day = production_work_date(occupancy.ends_at - timedelta(microseconds=1))
        matching = [period for period in candidates if period.ends_on == last_day]
        if len(matching) == 1:
            return candidates, matching[0], ''
    return candidates, None, ''


def _active_changes(work_date):
    assigned_period = _current_periods(work_date).filter(
        watch_composition_id=OuterRef('employee__watch_composition_id'),
        watch_composition__is_active=True,
    )
    return EmployeeWatchShiftChange.objects.filter(
        watch_period__starts_on__lte=work_date, watch_period__ends_on__gte=work_date,
        watch_period__is_active=True, employee__is_active=True, employee__status__in=EMPLOYEE_SHIFT_STATUSES,
    ).filter(
        Q(watch_period__watch_composition__is_active=True) | Q(watch_period__watch_composition__isnull=True),
    ).filter(
        Q(watch_period__watch_composition_id=F('employee__watch_composition_id')) | ~Exists(assigned_period),
    ).order_by('employee_id', '-pk')


def watch_shifts_on(work_date, *, employee_ids):
    result = {}
    for change in _active_changes(work_date).filter(effective_on__lte=work_date, employee_id__in=employee_ids):
        result.setdefault(change.employee_id, change)
    return result


def watch_shift_changes_for_display(work_date, *, brigades=None):
    changes = _active_changes(work_date).select_related('employee', 'watch_period')
    if brigades is not None:
        changes = changes.filter(employee__brigade_number__in=brigades)
    rows = []
    earliest_visible = {}
    for change in changes:
        limit = earliest_visible.get(change.employee_id)
        if limit is not None and (limit <= work_date or change.effective_on >= limit):
            continue
        earliest_visible[change.employee_id] = change.effective_on
        ends_on = change.watch_period.ends_on
        if limit is not None:
            ends_on = min(ends_on, limit - timedelta(days=1))
        rows.append({
            'employee': change.employee.full_name,
            'employee_id': change.employee_id,
            'shift_type': change.shift_type,
            'effective_on': change.effective_on.strftime('%d.%m.%Y'),
            'ends_on': ends_on.strftime('%d.%m.%Y'),
            'shift_label': WORK_SHIFT_LABELS[change.shift_type],
            'pending': change.effective_on > work_date,
        })
    return sorted(rows, key=lambda row: row['employee'].casefold())


def _latest_watch_change(employee):
    return EmployeeWatchShiftChange.objects.filter(employee=employee).order_by('-pk').first()


def watch_shift_editor(employee, work_date, *, occupancy=None):
    candidates, period, reason = _watch_choices(employee, work_date, occupancy)
    if reason:
        return {'unavailable_reason': reason}
    latest = _latest_watch_change(employee)
    valid_ids = {option.pk for option in candidates}
    if not period and latest and latest.watch_period_id in valid_ids:
        period = latest.watch_period
    return {
        'watch_id': period.pk if period else None,
        'revision': latest.pk if latest else 0,
        'min_date': work_date.isoformat(),
        'periods': [
            {
                'id': option.pk,
                'label': f'{option.name} ({option.starts_on:%d.%m.%Y} – {option.ends_on:%d.%m.%Y})',
                'end_date': option.ends_on.isoformat(),
                'end_label': option.ends_on.strftime('%d.%m.%Y'),
            }
            for option in candidates
        ],
        'pending_label': (
            f'{WORK_SHIFT_LABELS[latest.shift_type]} с {latest.effective_on:%d.%m.%Y}'
            if latest and latest.watch_period_id in valid_ids and latest.effective_on > work_date else ''
        ),
    }


def save_watch_shift(*, employee, actor_access, watch_id, expected_revision, effective_on, shift_type, occupancy=None):
    # Caller holds the employee lock in the resident card write transaction.
    today = production_work_date()
    candidates, _, reason = _watch_choices(employee, today, occupancy, lock=True)
    if reason:
        raise ValidationError(reason, code='watch_shift_stale')
    period = next((candidate for candidate in candidates if candidate.pk == watch_id), None)
    if not period:
        raise ValidationError('Текущая вахта изменилась. Откройте карточку заново.', code='watch_shift_stale')
    if not today <= effective_on <= period.ends_on:
        raise ValidationError('Выберите дату с текущих производственных суток до конца вахты.')
    if shift_type not in WORK_SHIFT_LABELS:
        raise ValidationError('Выберите «День» или «Ночь».')
    latest = _latest_watch_change(employee)
    if (latest.pk if latest else 0) != expected_revision:
        raise ValidationError('Смена уже изменена в другом окне. Откройте карточку заново.', code='watch_shift_stale')
    if latest and (latest.watch_period_id, latest.effective_on, latest.shift_type) == (period.pk, effective_on, shift_type):
        return latest
    return EmployeeWatchShiftChange.objects.create(
        employee=employee, watch_period=period, effective_on=effective_on,
        shift_type=shift_type, changed_by_access=actor_access,
    )

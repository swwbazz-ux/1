from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db.models import F

from core.production_time import production_work_date

from .models import EmployeeWatchShiftChange, ShiftType, WatchPeriod


WORK_SHIFT_LABELS = {ShiftType.DAY: 'День', ShiftType.NIGHT: 'Ночь'}


def current_watch_for_shift(employee, work_date, *, lock=False):
    if not employee.is_active or employee.status != employee.Status.ACTIVE or not employee.watch_composition_id:
        return None
    periods = WatchPeriod.objects.filter(
        watch_composition_id=employee.watch_composition_id,
        watch_composition__is_active=True,
        is_active=True,
        starts_on__lte=work_date,
        ends_on__gte=work_date,
    ).order_by('pk')
    if lock:
        periods = periods.select_for_update(of=('self',))
    candidates = list(periods[:2])
    return candidates[0] if len(candidates) == 1 else None


def _active_changes(work_date):
    return EmployeeWatchShiftChange.objects.filter(
        watch_period__starts_on__lte=work_date, watch_period__ends_on__gte=work_date,
        watch_period__is_active=True, employee__is_active=True, employee__status='active',
        watch_period__watch_composition_id=F('employee__watch_composition_id'),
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


def watch_shift_editor(employee, work_date):
    period = current_watch_for_shift(employee, work_date)
    if not period:
        return None
    latest = EmployeeWatchShiftChange.objects.filter(employee=employee, watch_period=period).order_by('-pk').first()
    return {
        'watch_id': period.pk,
        'revision': latest.pk if latest else 0,
        'min_date': work_date.isoformat(),
        'end_date': period.ends_on.isoformat(),
        'end_label': period.ends_on.strftime('%d.%m.%Y'),
        'pending_label': (
            f'{WORK_SHIFT_LABELS[latest.shift_type]} с {latest.effective_on:%d.%m.%Y}'
            if latest and latest.effective_on > work_date else ''
        ),
    }


def save_watch_shift(*, employee, actor_access, watch_id, expected_revision, effective_on, shift_type):
    # Caller holds the employee lock in the resident card write transaction.
    today = production_work_date()
    period = current_watch_for_shift(employee, today, lock=True)
    if not period or period.pk != watch_id:
        raise ValidationError('Текущая вахта изменилась или не определена. Откройте карточку заново.', code='watch_shift_stale')
    if not today <= effective_on <= period.ends_on:
        raise ValidationError('Выберите дату с текущих производственных суток до конца вахты.')
    if shift_type not in WORK_SHIFT_LABELS:
        raise ValidationError('Выберите «День» или «Ночь».')
    latest = EmployeeWatchShiftChange.objects.filter(employee=employee, watch_period=period).order_by('-pk').first()
    if (latest.pk if latest else 0) != expected_revision:
        raise ValidationError('Смена уже изменена в другом окне. Откройте карточку заново.', code='watch_shift_stale')
    if latest and (latest.effective_on, latest.shift_type) == (effective_on, shift_type):
        return latest
    return EmployeeWatchShiftChange.objects.create(
        employee=employee, watch_period=period, effective_on=effective_on,
        shift_type=shift_type, changed_by_access=actor_access,
    )

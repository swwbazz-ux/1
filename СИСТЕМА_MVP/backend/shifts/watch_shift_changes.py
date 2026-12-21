from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db.models import BigIntegerField, Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, Least
from django.utils import timezone

from core.production_time import business_localtime, production_day_bounds, production_work_date
from rotations.employee_watch_profile_changes import applied_watch_profile_changes_on, watch_profiles_on_date
from settlement.intervals import effective_ends_at
from users.models import Employee
from users.schedule_watches import belongs_to_deputy_watch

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
    profile = watch_profiles_on_date(work_date, [employee.pk]).get(employee.pk)
    if not profile:
        return [], None, 'Не удалось определить действующий профиль вахты сотрудника.'
    assigned = list(periods.filter(watch_composition_id=profile.watch_composition_id)) if profile.watch_composition_id else []
    if len(assigned) == 1:
        return assigned, assigned[0], ''
    if occupancy is None:
        return [], None, 'У сотрудника нет однозначной текущей вахты и действующего заселения.'

    candidates = assigned or list(periods)
    if not candidates:
        return [], None, ''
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


def _checkout_end(occupancy, moment):
    if occupancy is None or occupancy.ends_at is None:
        return None
    checkout_at = effective_ends_at(occupancy.ends_at, occupancy.terminated_at)
    return checkout_at if checkout_at > moment else None


def _checkout_last_day(checkout_at):
    return production_work_date(checkout_at - timedelta(microseconds=1))


def _arrival_dates(occupancy, work_date):
    from settlement.models import HousingPreparation

    if occupancy is None:
        return ()
    arrival = HousingPreparation.objects.filter(
        state=HousingPreparation.State.ACTIVE, arrival_from__lte=work_date,
    ).values_list('arrival_from', 'arrival_until').first()
    return tuple(dict.fromkeys(arrival or ()))


def _shift_start_limit(period, occupancy, arrival_dates):
    if period:
        return period.starts_on
    # Stays may be entered several days after the watch actually started.
    return arrival_dates[0] if arrival_dates else production_work_date(occupancy.starts_at)


def _active_changes(work_date, *, moment=None):
    from settlement.models import EmployeeBedOccupancy
    from settlement.services import effective_occupancy_at_q

    moment = moment or timezone.now()
    as_of = moment if production_work_date(moment) == work_date else production_day_bounds(work_date)[0]
    housed = EmployeeBedOccupancy.objects.filter(
        effective_occupancy_at_q(as_of), resident__employee_id=OuterRef('employee_id'),
    )
    stays = EmployeeBedOccupancy.objects.filter(replaced_by_application__isnull=True).alias(
        stay_end=Coalesce(Least('ends_at', 'terminated_at'), 'ends_at', 'terminated_at'),
    )
    continuation = stays.filter(resident_id=OuterRef('resident_id'), starts_at=OuterRef('stay_end')).filter(
        Q(stay_end__isnull=True) | Q(stay_end__gt=F('starts_at')),
    )
    # A transfer ends one occupancy and starts the next at the same instant.
    # A genuine checkout ends this change permanently, even after a later check-in.
    departed = stays.filter(
        resident__employee_id=OuterRef('employee_id'),
        stay_end__gt=OuterRef('changed_at'), stay_end__lte=as_of,
    ).filter(~Exists(continuation), stay_end__gt=F('starts_at'))
    applied = applied_watch_profile_changes_on(work_date).filter(employee_id=OuterRef('employee_id'))
    changes = EmployeeWatchShiftChange.objects.alias(
        effective_composition=Coalesce(Subquery(applied.values('new_watch_composition_id')[:1]),
                                       F('employee__watch_composition_id'), output_field=BigIntegerField()),
    )
    assigned_period = _current_periods(work_date).filter(
        watch_composition_id=OuterRef('effective_composition'),
        watch_composition__is_active=True,
    )
    calendar = (
        Q(watch_period__starts_on__lte=work_date, watch_period__ends_on__gte=work_date, watch_period__is_active=True)
        & (Q(watch_period__watch_composition__is_active=True) | Q(watch_period__watch_composition__isnull=True))
        & (Q(watch_period__watch_composition_id=F('effective_composition')) | ~Exists(assigned_period))
    )
    # A retrospective assignment can start before its stay was entered. It supplies
    # a shift for those earlier work days, never a bed or an attendance record.
    has_stay = Q(Exists(housed))
    if work_date < production_work_date(moment):
        has_stay |= Q(changed_at__gte=production_day_bounds(work_date)[1], effective_on__lte=work_date)
    until_checkout = Q(watch_period__isnull=True, checkout_at__gt=as_of) & has_stay
    until_move_out = Q(watch_period__isnull=True, checkout_at__isnull=True) & has_stay & ~Exists(departed)
    return changes.filter(
        calendar | until_checkout | until_move_out,
        employee__is_active=True, employee__status__in=EMPLOYEE_SHIFT_STATUSES,
    ).order_by('employee_id', '-pk')


def watch_shifts_on(work_date, *, employee_ids, moment=None):
    result = {}
    for change in _active_changes(work_date, moment=moment).filter(effective_on__lte=work_date, employee_id__in=employee_ids):
        result.setdefault(change.employee_id, change)
    return result


def end_residence_shifts(employee_id, checkout, moment):
    # Called under the employee and stay locks, before closing the current stay.
    # A backdated checkout can precede changed_at, so the usual departure check
    # alone would reactivate this assignment at the next check-in.
    changes = _active_changes(production_work_date(moment), moment=moment).filter(
        employee_id=employee_id, watch_period__isnull=True,
    )
    changes.update(checkout_at=checkout)


def watch_shift_changes_for_display(work_date, *, brigades=None):
    changes = list(_active_changes(work_date).select_related('employee', 'watch_period'))
    profiles = watch_profiles_on_date(work_date, {row.employee_id for row in changes}) if brigades is not None else {}
    rows = []
    earliest_visible = {}
    for change in changes:
        if brigades is not None and not belongs_to_deputy_watch(profiles.get(change.employee_id), brigades):
            continue
        limit = earliest_visible.get(change.employee_id)
        if limit is not None and (limit <= work_date or change.effective_on >= limit):
            continue
        earliest_visible[change.employee_id] = change.effective_on
        ends_on = None
        if change.checkout_at:
            ends_on = _checkout_last_day(change.checkout_at)
        elif change.watch_period_id:
            ends_on = change.watch_period.ends_on
        checkout_at = change.checkout_at
        if limit is not None:
            limit_end = limit - timedelta(days=1)
            ends_on = min(ends_on, limit_end) if ends_on else limit_end
            next_start, _ = production_day_bounds(limit)
            if checkout_at and checkout_at > next_start:
                checkout_at = None
        rows.append({
            'employee': change.employee.full_name,
            'employee_id': change.employee_id,
            'shift_type': change.shift_type,
            'effective_on': change.effective_on.strftime('%d.%m.%Y'),
            'ends_on': ends_on.strftime('%d.%m.%Y') if ends_on else '',
            'checkout_label': business_localtime(checkout_at).strftime('%d.%m.%Y %H:%M') if checkout_at else '',
            'until_move_out': not ends_on and not checkout_at,
            'shift_label': WORK_SHIFT_LABELS[change.shift_type],
            'pending': change.effective_on > work_date,
        })
    return sorted(rows, key=lambda row: row['employee'].casefold())


def _latest_watch_change(employee):
    return EmployeeWatchShiftChange.objects.filter(employee=employee).order_by('-pk').first()


def watch_shift_editor(employee, work_date, *, occupancy=None, moment=None):
    candidates, period, reason = _watch_choices(employee, work_date, occupancy)
    if reason:
        return {'unavailable_reason': reason}
    checkout_at = None
    if not candidates:
        checkout_at = _checkout_end(occupancy, moment or timezone.now())
    while_housed = not candidates and not checkout_at
    latest = _latest_watch_change(employee)
    valid_ids = {option.pk for option in candidates} or {None}
    if not period and latest and latest.watch_period_id in valid_ids:
        period = latest.watch_period
    pending = (
        latest and latest.effective_on > work_date and latest.watch_period_id in valid_ids
        and _active_changes(work_date, moment=moment).filter(pk=latest.pk).exists()
    )
    arrival_dates = _arrival_dates(occupancy, work_date)
    first_day = (min(option.starts_on for option in candidates) if candidates else
                 _shift_start_limit(None, occupancy, arrival_dates))
    return {
        'watch_id': period.pk if period else None,
        'revision': latest.pk if latest else 0,
        'min_date': first_day.isoformat(),
        'work_date': work_date.isoformat(),
        'arrival_dates': [day.isoformat() for day in arrival_dates if first_day <= day <= work_date],
        'until_move_out': while_housed,
        'until_checkout': {
            'end_date': _checkout_last_day(checkout_at).isoformat(),
            'end_label': business_localtime(checkout_at).strftime('%d.%m.%Y %H:%M'),
        } if checkout_at else None,
        'periods': [
            {
                'id': option.pk,
                'label': f'{option.name} ({option.starts_on:%d.%m.%Y} – {option.ends_on:%d.%m.%Y})',
                'start_date': option.starts_on.isoformat(),
                'end_date': option.ends_on.isoformat(),
                'end_label': option.ends_on.strftime('%d.%m.%Y'),
            }
            for option in candidates
        ],
        'pending_label': (
            f'{WORK_SHIFT_LABELS[latest.shift_type]} с {latest.effective_on:%d.%m.%Y}'
            if pending else ''
        ),
    }


def save_watch_shift(*, employee, actor_access, watch_id, expected_revision, effective_on, shift_type, occupancy=None):
    # Caller holds the employee lock in the resident card write transaction.
    now = timezone.now()
    today = production_work_date(now)
    candidates, _, reason = _watch_choices(employee, today, occupancy, lock=True)
    if reason:
        raise ValidationError(reason, code='watch_shift_stale')
    period = next((candidate for candidate in candidates if candidate.pk == watch_id), None)
    checkout_at = _checkout_end(occupancy, now) if not candidates and watch_id is None else None
    while_housed = not candidates and watch_id is None and occupancy is not None and checkout_at is None
    if not period and not checkout_at and not while_housed:
        raise ValidationError('Вахта или плановый выезд изменились. Откройте карточку заново.', code='watch_shift_stale')
    first_day = _shift_start_limit(period, occupancy, _arrival_dates(occupancy, today))
    if effective_on < first_day:
        raise ValidationError(f'Выберите дату начала смены не раньше {first_day:%d.%m.%Y}.')
    last_day = period.ends_on if period else (_checkout_last_day(checkout_at) if checkout_at else None)
    if last_day and effective_on > last_day:
        bound = 'планового выезда' if checkout_at else 'конца вахты'
        raise ValidationError(f'Выберите дату не позднее {last_day:%d.%m.%Y} (до {bound}).')
    if shift_type not in WORK_SHIFT_LABELS:
        raise ValidationError('Выберите «День» или «Ночь».')
    latest = _latest_watch_change(employee)
    if (latest.pk if latest else 0) != expected_revision:
        raise ValidationError('Смена уже изменена в другом окне. Откройте карточку заново.', code='watch_shift_stale')
    if (effective_on < today and latest and latest.effective_on > today
            and _active_changes(today, moment=now).filter(pk=latest.pk).exists()):
        raise ValidationError(
            f'С {latest.effective_on:%d.%m.%Y} уже запланирована смена «{WORK_SHIFT_LABELS[latest.shift_type]}». '
            'Изменение задним числом отменило бы это назначение.'
        )
    if latest and (latest.watch_period_id, latest.checkout_at, latest.effective_on, latest.shift_type) == (
        watch_id, checkout_at, effective_on, shift_type,
    ) and (not while_housed or _active_changes(today, moment=now).filter(pk=latest.pk).exists()):
        return latest
    return EmployeeWatchShiftChange.objects.create(
        employee=employee, watch_period=period, checkout_at=checkout_at, effective_on=effective_on,
        shift_type=shift_type, changed_by_access=actor_access,
    )

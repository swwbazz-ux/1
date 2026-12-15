"""Шкала дежурства и журнал действий для витрины руководства."""

from collections import Counter, defaultdict
from datetime import date, timedelta
from functools import wraps

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseBadRequest, HttpResponseForbidden, HttpResponseNotFound, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from assignments.models import HaulAssignmentHandoff
from core.production_time import business_localtime, production_shift_bounds, production_work_date
from shifts.models import ShiftType
from trips.dispatcher_dashboard_projection import dispatcher_complex_label
from trips.dispatcher_duty import FOREGROUND_HEARTBEAT, SESSION_LOGOUT, WINDOW_VALIDITY, WindowState
from trips.dispatcher_header import dispatcher_shift_queryset
from trips.models import DispatcherActionLog, DispatcherActionType, DispatcherDutyTracking
from users.active_role import role_session_state
from users.models import EmployeeAccess
from users.role_apps import get_role_app_for_request

from .views import parse_filter_date


STATE_LABELS = {'on': 'В пульте', 'out': 'Вне пульта', 'unknown': 'Нет данных', 'future': 'Предстоит'}
STRIP_STATES = {WindowState.VISIBLE: 'on', WindowState.HIDDEN: 'out', WindowState.CLOSED: 'out',
                WindowState.SIGNED_OUT: 'out', 'vacant': 'out', 'unknown': 'unknown', 'future': 'future'}
WINDOW_LABELS = {'on': 'Пульт на экране', 'background': 'Пульт в фоне', 'out': 'Пульт закрыт',
                 'no-shift': 'Смены нет', 'unknown': 'Нет данных о пульте', 'future': 'Предстоит'}
WINDOW_STATES = {**STRIP_STATES, WindowState.HIDDEN: 'background', 'vacant': 'no-shift'}
SHIFT_LABELS = {'shift-open': 'Смена открыта', 'shift-vacant': 'Вне смены',
                'unknown': 'Нет данных о смене', 'future': 'Предстоит'}
OPERATION_BAND_HOURS = 2
FEED_DAYS = 7


def clock(at):
    return business_localtime(at).strftime('%H:%M')


def duration(seconds, *, exact=False):
    if exact:
        hours, rest = divmod(int(seconds), 3600)
        minutes, secs = divmod(rest, 60)
        units = ((hours, 'ч'), (minutes, 'мин'), (secs, 'с'))
        return ' '.join(f'{n} {unit}' for n, unit in units if n) or '0 с'
    minutes = int(seconds // 60)
    if not minutes:
        return 'меньше минуты' if seconds else '0 мин'
    hours, mins = divmod(minutes, 60)
    return ' '.join(part for part in (f'{hours} ч' if hours else '', f'{mins} мин' if mins else '') if part)


def ordered_window_observations(shift):
    last_state = {}
    for row in sorted(shift.duty_windows.all(), key=lambda item: (item.started_at, item.pk)):
        key = (row.session_digest, row.window_id)
        if row.state == WindowState.HIDDEN and last_state.get(key) == WindowState.CLOSED:
            continue  # Legacy pages sent a final hidden beacon after closing.
        last_state[key] = row.state
        yield row


def window_ranges(shift, stop):
    """Yield confirmed and missing observations per window; an explicit logout ends the entire session."""
    windows = defaultdict(list)
    logouts = {}
    detailed_since = {}
    for row in ordered_window_observations(shift):
        if row.state == WindowState.ARCHIVE_VISIBLE:
            continue
        if row.window_id == SESSION_LOGOUT:
            logouts[row.session_digest] = row.started_at
        else:
            windows[(row.session_digest, row.window_id)].append(row)
            if row.window_id != FOREGROUND_HEARTBEAT:
                first = detailed_since.get(row.session_digest, row.started_at)
                detailed_since[row.session_digest] = min(first, row.started_at)
    for key, periods in windows.items():
        session_stop = min(logouts.get(key[0], stop), stop)
        if key[1] == FOREGROUND_HEARTBEAT:
            session_stop = min(session_stop, detailed_since.get(key[0], stop))
        for index, row in enumerate(periods):
            until = min(periods[index + 1].started_at, session_stop) if index + 1 < len(periods) else session_stop
            if until <= row.started_at:
                continue
            expiry = row.last_seen_at + WINDOW_VALIDITY[row.state] if row.state in WINDOW_VALIDITY else until
            confirmed = min(until, expiry)
            yield key, row.started_at, confirmed, row.state
            if confirmed < until and key[1] != FOREGROUND_HEARTBEAT:
                yield key, confirmed, until, 'unknown'
    for digest, at in logouts.items():
        yield (digest, SESSION_LOGOUT), at, stop, WindowState.SIGNED_OUT


def classify(active, tracking, at, shifts):
    staff = {key[0]: value for key, value in active.items() if len(key) == 1}
    if not staff:
        if not tracking or at < tracking:
            return 'unknown', 'За это время наблюдений нет', ''
        previously_open = any(s.closed_at and s.closed_at <= at for s in shifts)
        return 'vacant', 'Смена завершена, пост свободен' if previously_open else 'Смена не открыта', ''
    names = ', '.join(staff.values())
    observed = defaultdict(set)
    for key, state in active.items():
        if len(key) > 1 and key[0] in staff:
            observed[key[0]].add(state)
    states = set().union(*observed.values())
    if WindowState.VISIBLE in states:
        visible_names = (name for pk, name in staff.items() if WindowState.VISIBLE in observed[pk])
        return WindowState.VISIBLE, 'Пульт открыт на экране', ', '.join(visible_names)
    if 'unknown' in states or any(not observed.get(pk) for pk in staff):
        return 'unknown', 'Состояние пульта не подтверждено', names
    if WindowState.HIDDEN in states:
        return WindowState.HIDDEN, 'Все открытые окна пульта в фоне', names
    if WindowState.SIGNED_OUT in states:
        return WindowState.SIGNED_OUT, 'Выход из приложения', names
    return WindowState.CLOSED, 'Окна пульта закрыты', names


def timeline(start, end, now, tracking, shifts, *, ranges_for_shift=window_ranges):
    cutoff = min(max(now, start), end)
    # Process ends before starts at the same instant. All ranges are half-open.
    changes = defaultdict(lambda: ([], {}))
    changes[start]
    changes[cutoff]
    if tracking and start < tracking < cutoff:
        changes[tracking]

    def add(key, first, last, value):
        first, last = max(first, start), min(last, cutoff)
        if first < last:
            changes[first][1][key] = value
            changes[last][0].append(key)

    for shift in shifts:
        stop = min(shift.closed_at or cutoff, cutoff)
        add((shift.pk,), shift.opened_at, stop, shift.employee.full_name)
        for key, first, last, state in ranges_for_shift(shift, stop):
            add((shift.pk, *key), first, last, state)

    raw = []
    active = {}
    times = sorted(changes)
    for at, following in zip(times, times[1:]):
        remove, additions = changes[at]
        for key in remove:
            active.pop(key, None)
        active.update(additions)
        kind, reason, who = classify(active, tracking, at, shifts)
        if raw and raw[-1][2:] == [kind, reason, who]:
            raw[-1][1] = following
        else:
            raw.append([at, following, kind, reason, who])
    if cutoff < end:
        raw.append([cutoff, end, 'future', 'После времени среза', ''])
    return raw


def shift_timeline(start, end, now, tracking, shifts):
    """Union of recorded open shifts within a scheduled slot, independent of window signals."""
    cutoff = min(max(now, start), end)
    observed_from = max(start, min(tracking or cutoff, cutoff))
    ranges = []

    def append(first, last, state):
        if first >= last:
            return
        if ranges and ranges[-1][2] == state:
            ranges[-1][1] = last
        else:
            ranges.append([first, last, state])

    def gap(first, last):
        append(first, min(last, observed_from), 'unknown')
        append(max(first, observed_from), last, 'shift-vacant')

    cursor = start
    for shift in shifts:  # The report query orders by opening time.
        first, last = max(start, shift.opened_at), min(cutoff, shift.closed_at or cutoff)
        if last <= max(first, cursor):
            continue
        if cursor < first:
            gap(cursor, first)
        append(max(cursor, first), last, 'shift-open')
        cursor = last
    gap(cursor, cutoff)
    append(cutoff, end, 'future')
    return ranges


def journal_event(at, kind, title, person='', detail=''):
    local = business_localtime(at)
    return dict(at=local.isoformat(), time=clock(at), day=local.strftime('%d.%m.%Y'),
                kind=kind, title=title, person=person, detail=detail)


def operations(start, end, tracking, shifts):
    if not shifts:
        return []
    by_id = {shift.pk: shift for shift in shifts}
    rows = DispatcherActionLog.objects.filter(created_at__gte=start, created_at__lt=end)
    eligible = Q(actor_role_code='dispatcher', duty_shift_id__in=by_id)
    # Old rows have no acting role. Only include a historical action if its
    # author held the post and has no alternative role that can issue the command.
    staff_shifts = defaultdict(list)
    for shift in shifts:
        staff_shifts[shift.employee_id].append(shift)
    if tracking and start < tracking:
        other = EmployeeAccess.objects.filter(employee_id__in=staff_shifts.keys(),
            role__code__in=['admin', 'manager', 'site_manager', 'mining_master']).values_list('employee_id', flat=True)
        eligible |= Q(actor_role_code='', created_at__lt=tracking, actor_id__in=set(staff_shifts).difference(other))
    actions = list(rows.filter(eligible).select_related('actor').order_by('created_at', 'pk'))
    previous_complexes = defaultdict(set)
    historical_moves = {row.haul_assignment_id for row in actions if not row.actor_role_code and row.haul_assignment_id
                        and ' назначен под ' in row.target_summary}
    for handoff in (HaulAssignmentHandoff.objects.filter(target_assignment_id__in=historical_moves)
                    .select_related('source_excavator', 'target_assignment__excavator')):
        previous_complexes[handoff.target_assignment_id].add(
            f'{dispatcher_complex_label(handoff.source_excavator)} → {dispatcher_complex_label(handoff.target_assignment.excavator)}'
        )
    result = []
    for row in actions:
        duty_id = row.duty_shift_id
        if not row.actor_role_code:
            matches = [s.pk for s in staff_shifts[row.actor_id] if s.opened_at <= row.created_at
                       and (s.closed_at is None or row.created_at < s.closed_at)]
            if len(matches) != 1:
                continue
            duty_id = matches[0]
        else:
            own = by_id[duty_id]
            if (own.employee_id != row.actor_id or row.created_at < own.opened_at
                    or (own.closed_at is not None and row.created_at >= own.closed_at)):
                continue
        label = ('Изменение расстановки' if row.action_type == DispatcherActionType.CANCEL_ASSIGNMENT
                 else row.get_action_type_display())
        if row.action_type == 'report_source_correction' and row.duty_detail:
            summary = f'Рейс № {row.trip_id}' if row.trip_id else 'Рейс'
        else:
            summary = row.target_summary
        change = row.duty_detail
        if row.haul_assignment_id in historical_moves and not row.actor_role_code and ' назначен под ' in row.target_summary:
            routes = previous_complexes[row.haul_assignment_id]
            change = next(iter(routes)) if len(routes) == 1 else 'Предыдущий комплекс не записан'
        detail = ' · '.join(filter(None, (summary, change, row.reason)))
        event = journal_event(row.created_at, 'operation', label, row.actor.full_name, detail)
        if row.action_type == DispatcherActionType.SERVICE_CLOSE_SHIFT:
            event['closure'] = dict(target=summary, actor=row.actor.full_name, reason=row.reason,
                                    show_reason=True, detail=change)
        result.append((row.created_at, event, duty_id))
    return result


def build_slot(selected_date, shift_type, now, tracking, all_shifts, day_operations, *, tablet=None):
    start, end = production_shift_bounds(selected_date, shift_type)
    shifts = [s for s in all_shifts if start <= now and s.opened_at < end and (not s.closed_at or s.closed_at > start)]
    slot_operations = [op for op in day_operations if start <= op[0] < end and op[0] <= now]
    by_shift = Counter(duty_id for _, _, duty_id in slot_operations)
    seconds = (end - start).total_seconds()

    def staff_time(at):
        local = business_localtime(at)
        return clock(at) if local.date() == selected_date else local.strftime('%d.%m %H:%M')

    def percent(at):
        return round(100 * (at - start).total_seconds() / seconds, 5)

    def interval(first, last):
        length = (last - first).total_seconds()
        rounded = round((last - start).total_seconds()) - round((first - start).total_seconds())
        return dict(start=clock(first), end=clock(last), width=round(100 * length / seconds, 6),
                    duration=duration(length), exact_start=business_localtime(first).strftime('%H:%M:%S'),
                    exact_end=business_localtime(last).strftime('%H:%M:%S'),
                    exact_duration=duration(rounded, exact=True)), rounded

    totals = Counter()
    overview_seconds = Counter()
    parts, marks, staff = [], [], []
    events = list(tablet['events']) if tablet else []
    window_labels = tablet['labels'] if tablet else WINDOW_LABELS
    window_marks = []
    window_changes = set()
    for shift in shifts:
        who = shift.employee.full_name
        staff.append(dict(person=who, opened=staff_time(shift.opened_at), operations=by_shift[shift.pk],
                          closed=staff_time(shift.closed_at) if shift.closed_at and shift.closed_at <= now else None))
        if tablet:
            staff[-1]['summary'] = tablet['staff'].get(shift.pk, 'Нет данных с планшета')
        owns_start = start <= shift.opened_at < end
        if owns_start:
            opener = shift.opened_by.full_name if shift.opened_by_id else who
            events.append(journal_event(shift.opened_at, 'duty', 'Смена открыта', opener, who if opener != who else ''))
        if shift.closed_at and start < shift.closed_at <= min(end, now):
            automatic = shift.service_close_kind == 'auto_expired'
            closer = 'Система' if automatic else shift.closed_by.full_name if shift.closed_by_id else ''
            title = 'Служебное закрытие' if shift.is_service_closed else 'Смена завершена'
            detail = ' · '.join(filter(None, (who if closer and closer != who else '', shift.service_close_note)))
            event = journal_event(shift.closed_at, 'duty', title, closer or who, detail)
            reason = shift.service_close_note or (shift.get_service_close_kind_display() if automatic else '')
            event['closure'] = dict(owner=who, actor=closer, reason=reason, show_reason=shift.is_service_closed or bool(reason))
            events.append(event)
        if tablet:
            continue
        previous_states = {}
        for point in ordered_window_observations(shift):
            if point.state == WindowState.ARCHIVE_VISIBLE and start <= point.started_at < end and point.started_at <= now:
                events.append(journal_event(point.started_at, 'connection', 'Пульт был на экране', who,
                                            'Из архива связи сохранилась отдельная отметка.'))
            key = (point.session_digest, point.window_id)
            previous = previous_states.get(key)
            previous_states[key] = point.state
            at = point.started_at
            if not (start <= at < end and shift.opened_at <= at <= now and (not shift.closed_at or at < shift.closed_at)):
                continue
            if point.state == WindowState.HIDDEN and previous != WindowState.HIDDEN:
                title = 'Окно пульта в фоне'
            elif point.state == WindowState.VISIBLE and previous == WindowState.HIDDEN:
                title = 'Окно пульта вернулось на экран'
            else:
                continue
            event = journal_event(at, 'connection', title, who)
            event.update(window_mark=point.pk, signal='background' if point.state == WindowState.HIDDEN else 'on',
                         time=business_localtime(at).strftime('%H:%M:%S'))
            events.append(event)
            window_marks.append(dict(id=point.pk, left=percent(at), state=point.state, title=title, time=event['time'],
                                     person=who))
            window_changes.add((at, point.state, who))

    shift_edges = {value for s in shifts for value in (s.opened_at, s.closed_at) if value}
    window_intervals = tablet['timeline'] if tablet else timeline(start, end, now, tracking, shifts)
    for first, last, state, reason, who in window_intervals:
        code = STRIP_STATES[state]
        part, rounded_seconds = interval(first, last)
        overview_state = WINDOW_STATES[state]
        totals[code] += rounded_seconds
        overview_seconds[overview_state] += rounded_seconds
        parts.append(dict(part, state=code, label=STATE_LABELS[code], reason=reason, person=who,
                          overview_state=overview_state, overview_label=window_labels[overview_state]))
        if not tablet and who and first not in shift_edges and start < first < end and (first, state, who) not in window_changes:
            events.append(journal_event(first, 'connection', reason, who, 'Состояние рабочего окна'))
    band_counts = [0] * (12 // OPERATION_BAND_HOURS)
    for at, event, _ in slot_operations:
        band = int((at - start).total_seconds() // (OPERATION_BAND_HOURS * 3600))
        band_counts[band] += 1
        events.append(dict(event, operation_band=band))
        marks.append(dict(left=percent(at), time=clock(at), title=event['title'], at=event['at']))
    events.sort(key=lambda e: e['at'])
    live = start <= now < end
    shift_parts = []
    for first, last, state in shift_timeline(start, end, now, tracking, shifts):
        part, _ = interval(first, last)
        shift_parts.append(dict(part, state=state, label=SHIFT_LABELS[state]))
    current_duty = None
    if live:
        if any(s.opened_at <= now and (s.closed_at is None or s.closed_at > now) for s in shifts):
            current_duty = ('shift-open', 'Смена открыта')
        elif any(s.closed_at and s.closed_at <= now for s in shifts):
            current_duty = ('shift-vacant', 'Смена завершена')
        elif tracking and tracking <= now:
            current_duty = ('shift-vacant', 'Смена не открыта')
        else:
            current_duty = ('unknown', SHIFT_LABELS['unknown'])
    last_op = marks[-1]['time'] if marks else ''
    last_op_age = ''
    if live and marks:
        last_time = slot_operations[-1][0]
        last_op_age = duration((now - last_time).total_seconds())
    ticks = [dict(label=clock(start + timedelta(hours=h)), left=100 * h / 12)
             for h in range(0, 13, OPERATION_BAND_HOURS)]
    band_peak = max(1, max(band_counts))
    bands = [dict(index=i, hours=f'{ticks[i]["label"]}–{ticks[i + 1]["label"]}', count=count,
                  height=round(100 * count / band_peak))
             for i, count in enumerate(band_counts)]
    return dict(key=shift_type, label='Дневная смена' if shift_type == ShiftType.DAY else 'Ночная смена',
                start=clock(start), end=clock(end), staff=staff, parts=parts, events=events, marks=marks,
                shift_parts=shift_parts, current_duty=current_duty,
                window_marks=sorted(window_marks, key=lambda mark: (mark['left'], mark['id'])),
                ticks=ticks, count=len(marks), last_op=last_op, last_op_age=last_op_age, live=live, bands=bands,
                overview_totals=[dict(state=key, label=label, duration=duration(value, exact=value < 60),
                                      exact_duration=duration(value, exact=True))
                                 for key, label in window_labels.items() if (value := overview_seconds[key]) > 0],
                marker=percent(now) if live else None,
                totals=[dict(state=k, label=STATE_LABELS[k], seconds=totals[k], duration=duration(totals[k], exact=True))
                        for k in STATE_LABELS if totals[k] > 0])


def period_records(start, end, now, tracking):
    shifts = list(dispatcher_shift_queryset(open_only=False).filter(opened_at__lt=end, opened_at__lte=now)
                  .filter(Q(closed_at__gt=start) | Q(closed_at__isnull=True))
                  .select_related('employee', 'opened_by', 'closed_by').prefetch_related('duty_windows').order_by('opened_at', 'pk'))
    actions = operations(start, min(end, now + timedelta(microseconds=1)), tracking, shifts)
    return shifts, actions


def duty_report(selected_date, now=None):
    """Single-day representation for existing JSON consumers."""
    now = now or timezone.now()
    start, _ = production_shift_bounds(selected_date, ShiftType.DAY)
    _, end = production_shift_bounds(selected_date, ShiftType.NIGHT)
    tracking = DispatcherDutyTracking.objects.filter(pk=1).values_list('started_at', flat=True).first()
    shifts, actions = period_records(start, end, now, tracking)
    return dict(date=selected_date.isoformat(), as_of=business_localtime(now).strftime('%d.%m.%Y %H:%M'),
                tracking_began=business_localtime(tracking).strftime('%d.%m.%Y %H:%M') if tracking and start < tracking else '',
                now_clock=clock(now), live=start <= now < end,
                slots=[build_slot(selected_date, kind, now, tracking, shifts, actions) for kind in (ShiftType.DAY, ShiftType.NIGHT)])


def duty_feed(*, now, before=None, since=None, history_from=None):
    today = production_work_date(now)
    tracking = DispatcherDutyTracking.objects.filter(pk=1).values_list('started_at', flat=True).first()
    first_date = history_from
    if first_date is None:
        first_shift = dispatcher_shift_queryset(open_only=False).order_by('opened_at').values_list('opened_at', flat=True).first()
        first_date = production_work_date(min(at for at in (now, tracking, first_shift) if at))
    newest = min(today, before - timedelta(days=1)) if before else today
    oldest = max(first_date, newest - timedelta(days=FEED_DAYS - 1))
    if since:
        oldest = max(oldest, min(since, newest))

    days = []
    if newest >= oldest:
        start, _ = production_shift_bounds(oldest, ShiftType.DAY)
        _, end = production_shift_bounds(newest, ShiftType.NIGHT)
        shifts, actions = period_records(start, end, now, tracking)
        for offset in range((newest - oldest).days + 1):
            date = newest - timedelta(days=offset)
            slots = [build_slot(date, kind, now, tracking, shifts, actions)
                     for kind in (ShiftType.NIGHT, ShiftType.DAY) if production_shift_bounds(date, kind)[0] <= now]
            days.append({'date': date, 'slots': slots})
    return dict(days=days, date=today, now_clock=clock(now), as_of=business_localtime(now),
                tracking_began=business_localtime(tracking) if tracking else None,
                next_before=oldest.isoformat() if oldest > first_date and days else '')


def management_duty_access(view):
    @never_cache
    @wraps(view)
    def protected(request, *args, **kwargs):
        if not request.session.get('employee_access_id'):
            login_url = reverse('login', query={'form': '1', 'next': request.get_full_path()})
            return redirect(login_url)
        auth = role_session_state(request)
        app = get_role_app_for_request(request)
        if (not auth['authenticated'] or not auth['is_active'] or auth['access'].role.code != 'manager'
                or (app and app.role_code != 'manager') or getattr(request, 'observer_mode', False)):
            return HttpResponseForbidden('Для просмотра требуется роль руководства.')
        return view(request, auth['access'], *args, **kwargs)
    return protected


def management_duty_view(view):
    return management_duty_access(require_GET(view))


def dispatcher_history_start():
    return DispatcherDutyTracking.objects.filter(pk=1).values_list('history_from', flat=True).first()


class HistoryStartForm(forms.Form):
    history_from = forms.DateField(
        label='Показывать смены с', input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'min': '0002-01-01'}),
    )

    def __init__(self, *args, today, **kwargs):
        super().__init__(*args, label_suffix='', **kwargs)
        self.today = today
        self.fields['history_from'].widget.attrs['max'] = today.isoformat()

    def clean_history_from(self):
        value = self.cleaned_data['history_from']
        if not date(2, 1, 1) <= value <= self.today:
            raise forms.ValidationError('Укажите дату начала истории не позже текущей смены.')
        return value


@require_POST
@management_duty_access
def management_dispatcher_history(request, access):
    action = request.POST.get('action')
    if action == 'save':
        form = HistoryStartForm(request.POST, today=production_work_date(timezone.now()))
        if not form.is_valid():
            messages.error(request, 'Укажите дату начала истории не позже текущей смены.')
            return redirect('management_dispatcher_duty')
        history_from = form.cleaned_data['history_from']
    elif action == 'restore':
        history_from = None
    else:
        return HttpResponseBadRequest('Неизвестное действие с историей смен.')
    with transaction.atomic():
        tracking, _ = DispatcherDutyTracking.objects.select_for_update().get_or_create(pk=1)
        previous = tracking.history_from.isoformat() if tracking.history_from else ''
        if request.POST.get('previous_from', previous) != previous:
            messages.error(request, 'Другой руководитель изменил начало истории. Проверьте текущую дату.')
            return redirect('management_dispatcher_duty')
        tracking.history_from = history_from
        tracking.save(update_fields=['history_from'])
    if history_from:
        messages.success(request, f'История смен показывается с {history_from:%d.%m.%Y}.')
    else:
        messages.success(request, 'Вся история смен снова доступна.')
    return redirect('management_dispatcher_duty')


@management_duty_view
def management_dispatcher_duty(request, access):
    dates = {}
    for key in ('date', 'before', 'since'):
        value = request.GET.get(key)
        if value:
            parsed = parse_filter_date(value)
            if not parsed or not 1 < parsed.year < 9999:
                return HttpResponseBadRequest('Неверная дата смены.')
            dates[key] = parsed
    now = timezone.now()
    history_from = dispatcher_history_start()
    if request.GET.get('format') == 'json':
        selected_date = dates.get('date') or production_work_date(now)
        if history_from and selected_date < history_from:
            return HttpResponseNotFound('Эта дата скрыта в истории смен.')
        return JsonResponse(duty_report(selected_date, now))
    partial = request.GET.get('partial') == '1'
    before = dates.get('before')
    report = duty_feed(now=now, before=before, since=dates.get('since') if partial else None, history_from=history_from)
    # A plain archive link also works without incremental loading.
    if before and not partial and (not report['days'] or report['days'][0]['date'] < report['date']):
        current = duty_feed(now=now, since=report['date'], history_from=history_from)
        report['days'] = current['days'] + report['days']
    context = {'access': access, 'selected_date': report['date'], 'report': report, 'archive_page': bool(before),
               'history_from': history_from, 'duty_title': 'Смены диспетчеров', 'duty_tab': 'dispatcher_duty'}
    if not partial:
        context['history_form'] = HistoryStartForm(today=report['date'], initial={'history_from': history_from})
    template = 'reports/includes/dispatcher_duty_slots.html' if partial else 'reports/dispatcher_duty.html'
    return render(request, template, context)

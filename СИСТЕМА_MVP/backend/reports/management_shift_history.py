from dataclasses import dataclass, field
from datetime import datetime, timedelta

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from core.production_time import (
    assigned_shift_open_bounds,
    business_localtime,
    production_shift_bounds,
    production_shift_context,
)
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from downtimes.models import DowntimeEvent
from references.models import Equipment, EquipmentType
from shifts.models import EmployeeShift
from shifts.services import (
    aggregate_completed_trip_facts_by_shift,
    calculate_group_load_plans,
    calculate_progress_from_snapshot_facts,
    calculate_unstaffed_truck_plans,
    progress_cycle_visual_context,
)
from trips.models import (
    DispatcherActionLog,
    DispatcherActionType,
    Trip,
    TripClientAction,
    TripStatus,
)

from .dispatcher_shift_forms import natural_key

DEVICE_LOAD_SOURCES = ('excavator_device', 'driver_device')
LOAD_EVENT_TYPES = ('excavator.trip.loaded', 'excavator.free_bucket.loaded', 'driver.trip.loaded')
DEVICE_CLOCK_SUBSTITUTED = 'По часам устройства. В учёте применено время сервера'


@dataclass
class HistoryEvent:
    key: str
    kind: str
    title: str
    at: datetime | None
    details: list = field(default_factory=list)
    end: datetime | None = None
    ongoing: bool = False
    cancelled: bool = False
    truck_number: str = ''
    excavator_number: str = ''
    destination: str = ''
    actual_destination: str = ''
    reason: str = ''
    duration_in_shift: str = ''
    clock_note: str = ''
    registered_at: datetime | None = None
    registration_label: str = ''


def _time(value, *, server_time=False):
    if value is None:
        return 'Нет данных'
    label = business_localtime(value).strftime('%d.%m %H:%M:%S')
    return f'{label} (по серверу)' if server_time else label


def _duration(delta):
    seconds = int(delta.total_seconds())
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f'{hours} ч {minutes:02d} мин'
    if minutes:
        return f'{minutes} мин {seconds:02d} с' if seconds else f'{minutes} мин'
    return f'{seconds} с' if seconds else '0 мин'


def _substituted_receipts(event_types, **link):
    return OfflineFieldEvent.objects.filter(
        **link, event_type__in=event_types, status=OfflineFieldEventStatus.ACCEPTED,
        result_payload__time_source='server_receipt',
    )


def _substituted_time(timestamp_field, event_types, **link):
    return Exists(_substituted_receipts(event_types, **link).filter(received_at=OuterRef(timestamp_field)))


def _trip_receipts(event_types, time_field, received_field):
    return _substituted_receipts(event_types, trip_id=OuterRef('pk')).filter(
        Q(received_at=OuterRef(time_field)) | Q(received_at=OuterRef(received_field)),
    ).order_by('received_at', 'pk')


def _with_load_clock(trips):
    receipts = _trip_receipts(LOAD_EVENT_TYPES, 'loaded_at', 'load_received_at')
    return trips.annotate(
        load_device_action_at=Subquery(receipts.values('occurred_at')[:1]),
        load_action_received_at=Subquery(receipts.values('received_at')[:1]),
    )


def _driver_created_load():
    return Q(load_time_source='driver_device') | Exists(TripClientAction.objects.filter(
        trip_id=OuterRef('pk'), action_type='driver_manual_loaded',
    ))


def _period_trip_candidates(loading_shifts, driver_shifts, start, end):
    # The fleet needs several different aggregates over the same period. Narrow
    # their input once, before the per-trip receipt and device clock checks.
    # A linked trip can arrive days late, regardless of its own timestamps.
    period = (
        Q(loading_shift__in=loading_shifts) | Q(driver_control_shift__in=driver_shifts)
        | Q(unloading_shift__in=driver_shifts)
        | Q(loaded_at__gte=start, loaded_at__lt=end)
        | Q(completed_at__gte=start, completed_at__lt=end)
        | Q(completed_at__isnull=True, created_at__gte=start, created_at__lt=end)
    )
    # Bound SQL parameter lists on unusually large shifts. Never truncate results.
    limit = 4000
    ids = list(Trip.objects.filter(period).order_by().values_list('pk', flat=True)[:limit + 1])
    return Trip.objects.filter(pk__in=ids) if len(ids) <= limit else Trip.objects.all()


def _shift_trips(trips, equipment_ids, shifts, start, end, employee_scope):
    # A linked loading shift owns the trip. Legacy rows use the same fallback
    # as shift analytics, unless a dispatch time from the device is available.
    device_time = Q(
        load_time_source__in=DEVICE_LOAD_SOURCES, loaded_at__isnull=False, load_device_action_at__isnull=True,
    )
    legacy = ~device_time & (
        Q(status=TripStatus.COMPLETED, completed_at__gte=start, completed_at__lt=end)
        | Q(completed_at__isnull=True, created_at__gte=start, created_at__lt=end)
    )
    unlinked = Q(loading_shift__isnull=True) & (
        (device_time & Q(loaded_at__gte=start, loaded_at__lt=end))
        | legacy
    )
    if employee_scope is not None:
        unlinked &= (
            Q(excavator_operator_id__in=employee_scope)
            | (Q(excavator_operator__isnull=True, driver_id__in=employee_scope) & _driver_created_load())
        )
    return (
        _with_load_clock(trips.filter(excavator_id__in=equipment_ids))
        .filter(
            Q(status__in=(TripStatus.LOADED_WAITING_UNLOAD, TripStatus.COMPLETED, TripStatus.UNCONTROLLED))
            | (Q(status=TripStatus.CANCELLED) & device_time)
        )
        .filter(Q(loading_shift__in=shifts) | unlinked)
    )


def _load_times(trip):
    if trip.load_device_action_at or trip.load_time_source == 'server_receipt':
        # A corrected field clock can leave the device source on the Trip.
        # The matching accepted receipt then identifies the stored server instant.
        registered = trip.load_received_at or trip.loaded_at
        if trip.load_device_action_at:
            return trip.load_device_action_at, DEVICE_CLOCK_SUBSTITUTED, trip.load_action_received_at, 'Получено сервером'
        if registered:
            return None, 'Время получения сервером', registered, 'Получено сервером'
    sent_at = trip.loaded_at if trip.load_time_source in DEVICE_LOAD_SOURCES else None
    if trip.load_received_at:
        return sent_at, trip.get_load_time_source_display(), trip.load_received_at, 'Получено сервером'
    return sent_at, trip.get_load_time_source_display(), trip.created_at, 'Создание записи о рейсе'


def _trip_event(trip):
    sent_at, source, registered_at, label = _load_times(trip)
    destination = trip.assigned_dump_point.name if trip.assigned_dump_point_id else ''
    return HistoryEvent(
        key=f'trip-{trip.pk}',
        kind='trip',
        title=f'Отправка самосвала №{trip.truck.garage_number}',
        at=sent_at,
        registered_at=registered_at, registration_label=label,
        truck_number=trip.truck.garage_number,
        cancelled=trip.status == TripStatus.CANCELLED,
        destination=destination,
        details=[
            ('Время отправки', _time(sent_at)),
            (label, _time(registered_at)),
            ('Источник времени', source),
            ('Назначена разгрузка', destination or 'Нет данных'),
            ('Статус рейса', trip.get_status_display()),
        ],
    )


def _truck_trip_queries(trips, trucks, driver_shifts, loading_shifts, start, end, employee_scope):
    base = trips.filter(truck_id__in=trucks.order_by().values('pk'))
    dispatches = _with_load_clock(base)
    device_load = Q(load_time_source__in=DEVICE_LOAD_SOURCES, loaded_at__isnull=False, load_device_action_at__isnull=True)
    legacy_period = (
        Q(completed_at__gte=start, completed_at__lt=end)
        | Q(completed_at__isnull=True, created_at__gte=start, created_at__lt=end)
    )
    # A load can be recorded by the excavator even when the truck has no staffed shift.
    fallback_dispatch = Q(loading_shift__in=loading_shifts) | (
        Q(loading_shift__isnull=True) & (
            (device_load & Q(loaded_at__gte=start, loaded_at__lt=end)) | (~device_load & legacy_period)
        )
    )
    fallback_unload = legacy_period
    if employee_scope is not None:
        fallback_dispatch &= (
            Q(driver_id__in=employee_scope)
            | Q(driver__isnull=True, excavator_operator_id__in=employee_scope)
            | Q(driver__isnull=True, excavator_operator__isnull=True, loading_shift__employee_id__in=employee_scope)
        )
        fallback_unload &= Q(driver_id__in=employee_scope)
    dispatches = dispatches.filter(
        Q(status__in=(TripStatus.LOADED_WAITING_UNLOAD, TripStatus.COMPLETED, TripStatus.UNCONTROLLED))
        | (Q(status=TripStatus.CANCELLED) & device_load)
    ).filter(
        Q(driver_control_shift__in=driver_shifts, driver_control_shift__equipment_id=F('truck_id'))
        | (Q(driver_control_shift__isnull=True) & fallback_dispatch)
    )
    unloads = base.filter(status=TripStatus.COMPLETED).filter(
        Q(unloading_shift__in=driver_shifts, unloading_shift__equipment_id=F('truck_id'))
        | (Q(unloading_shift__isnull=True) & fallback_unload)
    )
    return dispatches, _with_unload_clock(unloads)


def _with_unload_clock(trips):
    # In a manual cycle the next load can also complete the previous trip. Its
    # receipt links to the new trip, while the action links the same event ID
    # to the completed trip. Reuse that ID to detect substituted clock times.
    cycle_receipt = _substituted_receipts(('driver.trip.loaded',)).filter(
        event_id=OuterRef('client_action_id'), received_at=OuterRef(OuterRef('completed_at')),
    ).order_by().values('occurred_at')[:1]
    adjusted_cycle = TripClientAction.objects.filter(
        trip_id=OuterRef('pk'), action_type='driver_manual_cycle_advanced',
    ).annotate(device_at=Subquery(cycle_receipt)).filter(device_at__isnull=False)
    return trips.annotate(
        unload_device_action_at=Coalesce(
            Subquery(_trip_receipts(
                ('driver.trip.unloaded', 'driver.trip.manual_completed'), 'completed_at', 'unload_received_at',
            ).values('occurred_at')[:1]),
            Subquery(adjusted_cycle.order_by('pk').values('device_at')[:1]),
        ),
        manual_entry=Exists(DispatcherActionLog.objects.filter(
            trip_id=OuterRef('pk'), action_type=DispatcherActionType.MANUAL_TRIP,
        )),
    )


def _recorded_unload_at(trip):
    if trip.unload_device_action_at:
        return trip.unload_device_action_at
    if trip.unload_time_source == 'driver_device' or (trip.manual_entry and trip.unload_time_source == 'unknown'):
        return trip.completed_at
    return None


def scoped_loads(trips, employee_scope):
    """A staffed loading shift owns the load. Only fall back to the actor without a shift."""
    if employee_scope is None:
        return trips
    return trips.filter(
        Q(loading_shift__employee_id__in=employee_scope)
        | Q(loading_shift__isnull=True, excavator_operator_id__in=employee_scope)
        | (Q(loading_shift__isnull=True, excavator_operator__isnull=True, driver_id__in=employee_scope)
           & _driver_created_load())
    )


def recorded_trip_action_times(trip_ids, *, loading, employee_scope=None):
    """Resolve the action clocks for the exact trips selected by a management total."""
    trips = Trip.objects.filter(pk__in=trip_ids).order_by()
    if loading:
        trips = scoped_loads(trips, employee_scope)
        clocks = _with_load_clock(trips).only('loaded_at', 'load_time_source', 'load_received_at', 'created_at')
        return {trip.pk: _load_times(trip)[0] for trip in clocks}
    if employee_scope is not None:
        trips = trips.filter(
            Q(unloading_shift__employee_id__in=employee_scope, unloading_shift__equipment_id=F('truck_id'))
            | Q(unloading_shift__isnull=True, driver_id__in=employee_scope)
        )
    clocks = _with_unload_clock(trips).only('completed_at', 'unload_time_source')
    return {trip.pk: _recorded_unload_at(trip) for trip in clocks}


def _truck_event(trip, kind):
    assigned = trip.assigned_dump_point.name if trip.assigned_dump_point_id else ''
    actual = trip.actual_dump_point.name if kind == 'unload' and trip.actual_dump_point_id else ''
    note = ''
    if kind == 'trip':
        at, source, registered_at, label = _load_times(trip)
        time_label = 'Время отправки'
        title = 'Отправка самосвала'
    else:
        at = _recorded_unload_at(trip)
        time_label = 'Время разгрузки'
        source = DEVICE_CLOCK_SUBSTITUTED if trip.unload_device_action_at else trip.get_unload_time_source_display()
        registered_at = trip.unload_received_at
        if not registered_at and (trip.unload_device_action_at or trip.unload_time_source == 'server_receipt'):
            registered_at = trip.completed_at or registered_at
        label = 'Получено сервером' if registered_at else ''
        if trip.manual_entry and trip.unload_time_source == 'unknown' and not trip.unload_device_action_at:
            source = note = 'Ручная запись'
        title = 'Завершение рейса'
    if source == 'Время получения сервером':
        note = 'Есть только время получения сервером'
    excavator = trip.excavator.garage_number
    details = [
        ('Рейс', f'№{trip.pk}'),
        (time_label, _time(at)), ('Источник времени', source),
        ('Загрузка', f'Экскаватор №{excavator}'), ('Назначена разгрузка', assigned or 'Нет данных'),
    ]
    if label and registered_at:
        details.insert(2, (label, _time(registered_at)))
    if kind == 'unload':
        details.append(('Точка по записи о разгрузке', actual or 'Нет данных'))
    details.append(('Статус рейса', trip.get_status_display()))
    return HistoryEvent(
        key=f'{kind}-{trip.pk}', kind=kind, title=title, at=at,
        registered_at=registered_at, registration_label=label,
        truck_number=trip.truck.garage_number, excavator_number=excavator,
        destination=assigned if kind == 'trip' else actual, actual_destination=actual,
        cancelled=trip.status == TripStatus.CANCELLED, clock_note=note, details=details,
    )


def _downtime_total(intervals):
    total = timedelta()
    previous_end = None
    for start, end in sorted(intervals):
        start = max(start, previous_end) if previous_end is not None else start
        if end > start:
            total += end - start
            previous_end = end
    return total


def _shift_hours(start, end):
    cursor = start
    while cursor < end:
        boundary = min(cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), end)
        yield cursor, boundary
        cursor = boundary


def _fleet_order(equipment):
    number = equipment.garage_number.strip()
    series = ' '.join(number.replace('-', ' ').split())
    return not number.isdecimal(), natural_key(series), number, equipment.pk


def _fleet_trip_counts(trips, equipment_field):
    return dict(
        trips.order_by().values(equipment_field).annotate(count=Count('pk')).values_list(equipment_field, 'count')
    )


def _fleet_shift_status(items, shifts, activity_ids, trip_counts, *, fact_kind, period_finished):
    latest = {}
    equipment_by_id = {item.pk: item for item in items}
    for shift in shifts.filter(equipment_id__in=equipment_by_id).select_related(
        'equipment', 'plan_group',
    ).order_by('-opened_at', '-pk'):
        latest.setdefault(shift.equipment_id, shift)
    planned = [shift.pk for shift in latest.values() if shift.plan_status]
    facts = aggregate_completed_trip_facts_by_shift(**{f'{fact_kind}_shift_ids': planned})[fact_kind]
    for item in items:
        shift = latest.get(item.pk)
        if shift and shift.closed_at:
            item.history_state = 'closed'
            item.history_state_label = 'Смена закрыта'
        elif shift:
            item.history_state = 'activity'
            item.history_state_label = 'Смена не закрыта' if period_finished else 'Смена открыта'
        elif item.pk in activity_ids:
            item.history_state = 'activity'
            item.history_state_label = 'Есть записи за смену'
        else:
            item.history_state = 'empty'
            item.history_state_label = 'Нет записей за смену'
        item.history_trip_count = trip_counts.get(item.pk, 0) if item.history_state != 'empty' else None
        item.history_has_shift = shift is not None
        item.history_plan = None
        if shift and shift.plan_status:
            progress = calculate_progress_from_snapshot_facts(shift, facts.get(shift.pk))
            if progress['progress_percent'] is not None:
                item.history_plan = progress_cycle_visual_context(progress['progress_percent'])


def equipment_fleets():
    types = list(EquipmentType.objects.values_list('pk', 'name'))
    excavator_fleet = Equipment.objects.filter(equipment_type_id__in=[
        pk for pk, name in types if name.casefold() == 'экскаватор'
    ])
    truck_fleet = Equipment.objects.filter(equipment_type_id__in=[
        pk for pk, name in types if 'самосвал' in name.casefold()
    ])
    return excavator_fleet, truck_fleet


def _period_shifts(date, shift_type):
    open_start, open_end = assigned_shift_open_bounds(date, shift_type)
    return EmployeeShift.objects.filter(
        shift_type=shift_type,
        opened_at__gte=open_start,
        opened_at__lt=open_end,
    )


def build_live_fleet(as_of, employee_scope=None):
    """Active directory equipment and its own shifts in the current production period."""
    period = production_shift_context(as_of)
    if employee_scope is None:
        fleets = [
            sorted(query.filter(is_active=True).only('pk', 'garage_number').order_by(), key=_fleet_order)
            for query in equipment_fleets()
        ]
    else:
        # A scoped site needs the same evidence of ownership as the linked history card.
        visible = build_shift_history(
            period.production_date, period.shift_type, None, employee_scope, now=as_of, include_fleet_status=False,
        )
        fleets = [[item for item in visible[key] if item.is_active] for key in ('excavators', 'trucks')]

    excavators, trucks = fleets
    own_shifts = _period_shifts(period.production_date, period.shift_type).filter(
        Q(equipment_id__in=[item.pk for item in excavators], workplace_code__in=('excavator_operator', ''))
        | Q(equipment_id__in=[item.pk for item in trucks], workplace_code__in=('driver', '')),
        opened_at__lte=as_of,
    )
    if employee_scope is not None:
        own_shifts = own_shifts.filter(employee_id__in=employee_scope)
    # A closed session from another operator can overlap an open one in imported records.
    own_shifts = own_shifts.only('equipment_id', 'opened_at', 'closed_at').annotate(
        is_open=Q(closed_at__isnull=True) | Q(closed_at__gt=as_of),
        open_from_receipt=_substituted_time(
            'opened_at', ('excavator.shift.opened', 'driver.shift.opened'), shift_id=OuterRef('pk'),
        ),
        close_from_receipt=_substituted_time(
            'closed_at', ('excavator.shift.closed', 'driver.shift.closed'), shift_id=OuterRef('pk'),
        ),
    )
    latest = {}
    for shift in own_shifts.order_by('-is_open', '-opened_at', '-pk'):
        if shift.equipment_id in latest:
            continue
        if shift.is_open:
            action, at = 'Открыта', None if shift.open_from_receipt else shift.opened_at
        else:
            action, at = 'Закрыта', None if shift.close_from_receipt else shift.closed_at
        latest[shift.equipment_id] = (shift.is_open, f'{action} в {business_localtime(at):%H:%M}' if at else action)

    groups = []
    for key, title, label, equipment in (
        ('excavator', 'Экскаваторы', 'Экскаватор', excavators),
        ('truck', 'Самосвалы', 'Самосвал', trucks),
    ):
        opened_rows, other_rows = [], []
        for item in equipment:
            is_open, status_label = latest.get(item.pk, (False, ''))
            rows = opened_rows if is_open else other_rows
            rows.append({'id': item.pk, 'number': item.garage_number, 'status_label': status_label})
        groups.append({
            'key': key, 'title': title, 'label': label, 'total': len(equipment),
            'icon': f'img/equipment/{key}-gray.png',
            'buckets': (
                {'key': 'open', 'label': 'В смене', 'rows': opened_rows},
                {'key': 'outside', 'label': 'Без открытой смены', 'rows': other_rows},
            ),
        })
    return {'period': period, 'groups': groups}


def build_shift_history(date, shift_type, equipment_id, employee_scope=None, *, now=None, include_fleet_status=True):
    now = now or timezone.now()
    start, end = production_shift_bounds(date, shift_type)
    excavator_fleet, truck_fleet = equipment_fleets()
    period_shifts = _period_shifts(date, shift_type)
    loading_shifts = period_shifts.filter(
        equipment_id__in=excavator_fleet.order_by().values('pk'), workplace_code__in=('excavator_operator', ''),
    )
    excavator_shifts = loading_shifts
    driver_shifts = period_shifts.filter(
        equipment_id__in=truck_fleet.order_by().values('pk'), workplace_code__in=('driver', ''),
    )
    if employee_scope is not None:
        excavator_shifts = excavator_shifts.filter(employee_id__in=employee_scope)
        driver_shifts = driver_shifts.filter(employee_id__in=employee_scope)
    # The card needs one machine. Keep the shifts above fleet-wide so a truck
    # can still be attributed to the loading excavator's shift.
    if equipment_id is not None and not include_fleet_status:
        excavator_fleet = excavator_fleet.filter(pk=equipment_id)
        truck_fleet = truck_fleet.filter(pk=equipment_id)
        trips = Trip.objects.all()
    else:
        trips = _period_trip_candidates(loading_shifts, driver_shifts, start, end)
    excavator_trips = _shift_trips(
        trips, excavator_fleet.order_by().values('pk'), excavator_shifts, start, end, employee_scope,
    )
    truck_dispatches, truck_unloads = _truck_trip_queries(
        trips, truck_fleet, driver_shifts, loading_shifts, start, end, employee_scope,
    )
    downtimes = DowntimeEvent.objects.filter(
        started_at__lt=min(end, now),
    ).filter(Q(ended_at__gt=start) | Q(ended_at__isnull=True) | Q(started_at__gte=start))
    if employee_scope is not None:
        downtimes = downtimes.filter(
            Q(subject_employee_id__in=employee_scope)
            | Q(subject_employee__isnull=True, employee_id__in=employee_scope)
        )
    shared_choices = Q(pk__in=downtimes.order_by().values('equipment_id'))
    # A directory entry alone does not establish a site in scoped installations.
    if employee_scope is None:
        shared_choices |= Q(is_active=True)
    excavators = sorted(excavator_fleet.filter(
        shared_choices | Q(pk__in=excavator_shifts.order_by().values('equipment_id'))
        | Q(pk__in=excavator_trips.order_by().values('excavator_id'))
    ).order_by(), key=_fleet_order)
    trucks = sorted(truck_fleet.filter(
        shared_choices | Q(pk__in=driver_shifts.order_by().values('equipment_id'))
        | Q(pk__in=truck_dispatches.order_by().values('truck_id'))
        | Q(pk__in=truck_unloads.order_by().values('truck_id'))
    ).order_by(), key=_fleet_order)
    if include_fleet_status:
        downtime_ids = set(downtimes.order_by().values_list('equipment_id', flat=True).distinct())
        excavator_counts = _fleet_trip_counts(excavator_trips.exclude(status=TripStatus.CANCELLED), 'excavator_id')
        truck_counts = _fleet_trip_counts(truck_unloads, 'truck_id')
        excavator_activity = downtime_ids | excavator_counts.keys()
        truck_load_ids = set(
            truck_dispatches.exclude(status=TripStatus.CANCELLED).order_by().values_list('truck_id', flat=True).distinct(),
        )
        truck_activity = downtime_ids | truck_counts.keys() | truck_load_ids
        _fleet_shift_status(
            excavators, excavator_shifts, excavator_activity, excavator_counts,
            fact_kind='loading', period_finished=now >= end,
        )
        _fleet_shift_status(
            trucks, driver_shifts, truck_activity, truck_counts, fact_kind='unloading', period_finished=now >= end,
        )
        unstaffed_excavators = [item for item in excavators if not item.history_has_shift and item.history_trip_count]
        if unstaffed_excavators:
            driver_loads = excavator_trips.filter(
                _driver_created_load(), loading_shift__isnull=True,
                excavator_id__in=[item.pk for item in unstaffed_excavators],
            ).exclude(status=TripStatus.CANCELLED)
            driver_load_ids = set(driver_loads.order_by().values_list('excavator_id', flat=True).distinct())
            driver_plans = calculate_group_load_plans(
                (item for item in unstaffed_excavators if item.pk in driver_load_ids),
                date, shift_type, driver_loads, equipment_field='excavator_id',
                group_cutoff=end if now >= end else None,
            )
            for item in unstaffed_excavators:
                if item.pk not in driver_load_ids:
                    continue
                item.history_driver_load_outside_shift = True
                item.history_state_label = 'Рейсы оформлены водителем, смена экскаватора не открыта'
                plan = driver_plans.get(item.pk)
                if plan and plan['progress_percent'] is not None:
                    item.history_plan = progress_cycle_visual_context(plan['progress_percent'])
                    item.history_plan_from_loads = True
        unstaffed = [item for item in trucks if not item.history_has_shift and item.pk in truck_load_ids]
        fallback_plans = calculate_unstaffed_truck_plans(
            unstaffed, date, shift_type, truck_dispatches, group_cutoff=end if now >= end else None,
        )
        for item in unstaffed:
            item.history_state_label = 'Есть погрузки, смена водителя не открыта'
            plan = fallback_plans.get(item.pk)
            if plan and plan['progress_percent'] is not None:
                item.history_plan = progress_cycle_visual_context(plan['progress_percent'])
                item.history_plan_from_loads = True
    equipment, kind = next(
        ((item, kind) for kind, items in (('excavator', excavators), ('truck', trucks))
         for item in items if item.pk == equipment_id), (None, ''),
    )
    context = {
        'excavators': excavators, 'trucks': trucks, 'equipment': equipment, 'equipment_kind': kind,
        'start': start, 'end': end,
    }
    if equipment is None:
        return context

    if kind == 'truck':
        shifts = driver_shifts
        role = 'driver'
        related = ('truck', 'excavator', 'assigned_dump_point', 'actual_dump_point')
        dispatches = list(truck_dispatches.filter(truck=equipment).select_related(*related))
        unloads = list(truck_unloads.filter(truck=equipment).select_related(*related))
        trip_events = [_truck_event(trip, 'trip') for trip in dispatches]
        trip_events.extend(_truck_event(trip, 'unload') for trip in unloads)
        completed_count = len(unloads)
    else:
        shifts = excavator_shifts
        role = 'excavator'
        dispatches = list(excavator_trips.filter(excavator=equipment).select_related('truck', 'assigned_dump_point'))
        trip_events = [_trip_event(trip) for trip in dispatches]
        completed_count = sum(trip.status == TripStatus.COMPLETED for trip in dispatches)
    shifts = list(shifts.filter(equipment=equipment).annotate(
        open_from_receipt=_substituted_time('opened_at', (f'{role}.shift.opened',), shift_id=OuterRef('pk')),
        close_from_receipt=_substituted_time('closed_at', (f'{role}.shift.closed',), shift_id=OuterRef('pk')),
    ).order_by('opened_at', 'pk'))
    downtimes = downtimes.filter(equipment=equipment).annotate(
        start_from_receipt=_substituted_time(
            'started_at', (f'{role}.downtime.started',), downtime_event_id=OuterRef('pk'),
        ),
        end_from_receipt=_substituted_time(
            'ended_at', (f'{role}.downtime.ended',), downtime_event_id=OuterRef('pk'),
        ),
    ).select_related('reason').order_by('started_at', 'pk')
    events = []
    for shift in shifts:
        events.append(HistoryEvent(
            f'open-{shift.pk}', 'shift', 'Открытие смены', shift.opened_at,
            clock_note='По времени сервера' if shift.open_from_receipt else '',
        ))
        if shift.closed_at:
            title = 'Служебное закрытие смены' if shift.is_service_closed else 'Закрытие смены'
            events.append(HistoryEvent(
                f'close-{shift.pk}', 'shift', title, shift.closed_at,
                [('Время закрытия', _time(shift.closed_at, server_time=shift.close_from_receipt))],
                clock_note='По времени сервера' if shift.close_from_receipt else '',
            ))
    events.extend(trip_events)

    intervals = []
    for downtime in downtimes:
        period_start = max(downtime.started_at, start)
        period_end = min(downtime.ended_at or now, end, now)
        if period_end < period_start:
            continue
        intervals.append((period_start, period_end))
        elapsed = (downtime.ended_at or now) - downtime.started_at
        in_shift = period_end - period_start
        details = [
            ('Начало', _time(downtime.started_at, server_time=downtime.start_from_receipt)),
            ('Конец', _time(downtime.ended_at, server_time=downtime.end_from_receipt) if downtime.ended_at else 'Не закрыт'),
            ('Длительность', _duration(elapsed)),
            ('Причина', downtime.reason.name),
        ]
        if in_shift != elapsed:
            details.insert(3, ('В этой смене', _duration(in_shift)))
        events.append(HistoryEvent(
            key=f'downtime-{downtime.pk}',
            kind='downtime',
            title='Простой',
            at=period_start,
            end=period_end,
            ongoing=downtime.ended_at is None,
            duration_in_shift=_duration(in_shift),
            reason=downtime.reason.name,
            clock_note='Учтено время сервера' if downtime.start_from_receipt or downtime.end_from_receipt else '',
            details=details,
        ))

    events.sort(key=lambda event: (
        event.at is None and event.registered_at is None, event.at or event.registered_at or end, event.key,
    ))
    shift_still_open = any(shift.closed_at is None for shift in shifts)
    if shift_still_open:
        close_label = 'Смена ещё идёт' if now < end else 'Не закрыта'
    elif shifts:
        last_close = max(shifts, key=lambda shift: shift.closed_at)
        close_label = _time(last_close.closed_at, server_time=last_close.close_from_receipt)
    else:
        close_label = 'Нет данных'
    return {
        **context,
        'events': events,
        'hours': list(_shift_hours(start, end)),
        'as_of': now,
        'opened': _time(shifts[0].opened_at, server_time=shifts[0].open_from_receipt) if shifts else 'Нет данных',
        'closed': close_label,
        'sent_count': sum(trip.status != TripStatus.CANCELLED for trip in dispatches),
        'completed_count': completed_count,
        'downtime_total': _duration(_downtime_total(intervals)),
        'downtime_count': len(intervals),
    }

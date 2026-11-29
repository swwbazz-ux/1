from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from core.production_time import (
    assigned_shift_open_bounds,
    business_localtime,
    production_shift_bounds,
)
from downtimes.models import DowntimeEvent
from references.models import Equipment
from shifts.models import EmployeeShift
from trips.models import Trip, TripStatus

DEVICE_LOAD_SOURCES = ('excavator_device', 'driver_device')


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
    destination: str = ''
    reason: str = ''
    duration_in_shift: str = ''
    clock_note: str = ''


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


def _substituted_time(timestamp_field, event_types, **link):
    return Exists(OfflineFieldEvent.objects.filter(
        **link,
        event_type__in=event_types,
        received_at=OuterRef(timestamp_field),
        status=OfflineFieldEventStatus.ACCEPTED,
        result_payload__time_source='server_receipt',
    ))


def _shift_trips(equipment_ids, shifts, start, end, employee_scope):
    # A linked loading shift owns the trip. Legacy rows use the same fallback
    # as shift analytics, unless a dispatch time from the device is available.
    device_time = Q(
        load_time_source__in=DEVICE_LOAD_SOURCES, loaded_at__isnull=False, dispatch_from_receipt=False,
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
        unlinked &= Q(excavator_operator_id__in=employee_scope)
    return (
        Trip.objects.filter(excavator_id__in=equipment_ids)
        .annotate(dispatch_from_receipt=_substituted_time(
            'loaded_at', ('excavator.trip.loaded', 'driver.trip.loaded'), trip_id=OuterRef('pk'),
        ))
        .filter(
            Q(status__in=(TripStatus.LOADED_WAITING_UNLOAD, TripStatus.COMPLETED, TripStatus.UNCONTROLLED))
            | (Q(status=TripStatus.CANCELLED) & device_time)
        )
        .filter(Q(loading_shift__in=shifts) | unlinked)
    )


def _trip_event(trip):
    sent_at = (
        trip.loaded_at if trip.load_time_source in DEVICE_LOAD_SOURCES and not trip.dispatch_from_receipt else None
    )
    destination = trip.assigned_dump_point.name if trip.assigned_dump_point_id else ''
    return HistoryEvent(
        key=f'trip-{trip.pk}',
        kind='trip',
        title=f'Отправка самосвала №{trip.truck.garage_number}',
        at=sent_at,
        truck_number=trip.truck.garage_number,
        cancelled=trip.status == TripStatus.CANCELLED,
        destination=destination,
        details=[
            ('Время отправки', _time(sent_at)),
            ('Назначена разгрузка', destination or 'Нет данных'),
            ('Статус рейса', trip.get_status_display()),
        ],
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


def build_shift_history(date, shift_type, equipment_id, employee_scope=None, *, now=None):
    now = now or timezone.now()
    start, end = production_shift_bounds(date, shift_type)
    open_start, open_end = assigned_shift_open_bounds(date, shift_type)
    fleet = Equipment.objects.filter(equipment_type__name__iexact='Экскаватор')
    shifts = EmployeeShift.objects.filter(
        equipment_id__in=fleet.order_by().values('pk'),
        shift_type=shift_type,
        opened_at__gte=open_start,
        opened_at__lt=open_end,
    ).filter(Q(workplace_code='excavator_operator') | Q(workplace_code=''))
    if employee_scope is not None:
        shifts = shifts.filter(employee_id__in=employee_scope)
    trips = _shift_trips(fleet.order_by().values('pk'), shifts, start, end, employee_scope)
    downtimes = DowntimeEvent.objects.filter(
        started_at__lt=min(end, now),
    ).filter(Q(ended_at__gt=start) | Q(ended_at__isnull=True) | Q(started_at__gte=start))
    if employee_scope is not None:
        downtimes = downtimes.filter(
            Q(subject_employee_id__in=employee_scope)
            | Q(subject_employee__isnull=True, employee_id__in=employee_scope)
        )
    recorded_equipment = (
        Q(pk__in=shifts.order_by().values('equipment_id'))
        | Q(pk__in=trips.order_by().values('excavator_id'))
        | Q(pk__in=downtimes.order_by().values('equipment_id'))
    )
    # In a scoped installation a directory entry alone doesn't establish which site owns it.
    choices = recorded_equipment if employee_scope is not None else (Q(is_active=True) | recorded_equipment)
    excavators = list(fleet.filter(choices).order_by('garage_number', 'id'))
    equipment = next((item for item in excavators if item.pk == equipment_id), None)
    context = {'excavators': excavators, 'equipment': equipment, 'start': start, 'end': end}
    if equipment is None:
        return context

    shifts = list(shifts.filter(equipment=equipment).annotate(close_from_receipt=_substituted_time(
        'closed_at', ('excavator.shift.closed',), shift_id=OuterRef('pk'),
    )).order_by('opened_at', 'pk'))
    trips = list(trips.filter(excavator=equipment).select_related('truck', 'assigned_dump_point'))
    downtimes = downtimes.filter(equipment=equipment).annotate(
        start_from_receipt=_substituted_time(
            'started_at', ('excavator.downtime.started',), downtime_event_id=OuterRef('pk'),
        ),
        end_from_receipt=_substituted_time(
            'ended_at', ('excavator.downtime.ended',), downtime_event_id=OuterRef('pk'),
        ),
    ).select_related('reason').order_by('started_at', 'pk')
    events = []
    for shift in shifts:
        events.append(HistoryEvent(f'open-{shift.pk}', 'shift', 'Открытие смены', shift.opened_at))
        if shift.closed_at:
            title = 'Служебное закрытие смены' if shift.is_service_closed else 'Закрытие смены'
            events.append(HistoryEvent(
                f'close-{shift.pk}', 'shift', title, shift.closed_at,
                [('Время закрытия', _time(shift.closed_at, server_time=shift.close_from_receipt))],
                clock_note='По времени сервера' if shift.close_from_receipt else '',
            ))
    events.extend(_trip_event(trip) for trip in trips)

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

    events.sort(key=lambda event: (event.at is None, event.at or end, event.key))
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
        'opened': _time(shifts[0].opened_at if shifts else None),
        'closed': close_label,
        'sent_count': sum(trip.status != TripStatus.CANCELLED for trip in trips),
        'completed_count': sum(trip.status == TripStatus.COMPLETED for trip in trips),
        'downtime_total': _duration(_downtime_total(intervals)),
        'downtime_count': len(intervals),
    }

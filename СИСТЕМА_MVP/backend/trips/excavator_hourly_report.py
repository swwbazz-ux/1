from collections import defaultdict
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import formats, timezone

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from downtimes.models import DowntimeEvent
from shifts.equipment_plan_groups import equipment_is_belaz_truck, equipment_is_nhl_truck

from .models import Trip, TripClientAction, TripStatus


REPEAT_LOAD_WINDOW = timedelta(seconds=20)


def _repeats_previous_passive_load(trip):
    """Group a rapid second mark for the same unconfirmed shipment at its first loading time."""
    previous = getattr(trip, 'superseded_trip', None)
    if previous is None or previous.status != TripStatus.UNCONTROLLED:
        return False
    if (
        not trip.loading_shift_id
        or previous.loading_shift_id != trip.loading_shift_id
        or previous.excavator_id != trip.excavator_id
        or previous.excavator_operator_id != trip.excavator_operator_id
        or previous.truck_id != trip.truck_id
        or not trip.assigned_dump_point_id
        or previous.assigned_dump_point_id != trip.assigned_dump_point_id
        or not trip.volume_m3
        or previous.volume_m3 != trip.volume_m3
        or not (previous.driver_participation_recorded and trip.driver_participation_recorded)
        or previous.driver_control_shift_id
        or trip.driver_control_shift_id
        or previous.completed_at
        or previous.unload_received_at
        or previous.actual_dump_point_id
        or not previous.loaded_at
        or not trip.previous_load_mark_at
        or not trip.load_mark_at
    ):
        return False
    # A queued batch can reach the server seconds apart even when the loads were
    # far apart on the machine. Use the two original marks to bound the repeat.
    return (
        timedelta(0) < trip.load_mark_at - trip.previous_load_mark_at <= REPEAT_LOAD_WINDOW
        and previous.loaded_at <= trip.loaded_at
    )


def _period_label(start, end):
    if start.date() == end.date():
        return f'{start:%H:%M}–{end:%H:%M}'
    return f'{start:%d.%m %H:%M}–{end:%d.%m %H:%M}'


def _fleet_code(trip):
    belongs_to_belaz = equipment_is_belaz_truck(trip.truck)
    belongs_to_nhl = equipment_is_nhl_truck(trip.truck)
    if belongs_to_belaz == belongs_to_nhl:
        return 'unknown'
    return 'belaz' if belongs_to_belaz else 'nhl'


def _duration_label(duration_seconds):
    if duration_seconds <= 0:
        return '0 мин'
    if duration_seconds < 60:
        return '<1 мин'
    return f'{duration_seconds // 60} мин'


def build_excavator_hourly_report(excavator, *, captured_at=None, snapshot_version=0):
    captured_at = captured_at or timezone.now()
    local_now = timezone.localtime(captured_at)
    current_start = local_now.replace(minute=0, second=0, microsecond=0)
    previous_start = current_start - timedelta(hours=1)

    load_actions = TripClientAction.objects.filter(
        trip_id=OuterRef('trip_id'),
        client_action_id=OuterRef('event_id'),
        action_type='truck_loaded',
    )
    load_marks = OfflineFieldEvent.objects.filter(
        event_type='excavator.trip.loaded',
        status=OfflineFieldEventStatus.ACCEPTED,
    ).filter(Exists(load_actions)).order_by('occurred_at', 'id').values('occurred_at')
    possible_repeat_marks = load_marks.filter(
        Q(payload__load_intent__isnull=True) | ~Q(payload__load_intent='new_cycle'),
    )
    trips = (
        Trip.objects
        .filter(
            excavator=excavator,
            loaded_at__gte=previous_start,
            loaded_at__lt=captured_at,
        )
        .exclude(status=TripStatus.CANCELLED)
        .select_related('assigned_dump_point', 'truck__equipment_type', 'truck__model', 'superseded_trip')
        .annotate(
            load_source_event_id=Subquery(
                TripClientAction.objects.filter(
                    trip_id=OuterRef('pk'), action_type__in=('truck_loaded', 'free_bucket_loaded'),
                ).order_by('-created_at', '-id').values('client_action_id')[:1]
            ),
            load_mark_at=Subquery(possible_repeat_marks.filter(trip_id=OuterRef('pk'))[:1]),
            previous_load_mark_at=Subquery(load_marks.filter(trip_id=OuterRef('superseded_trip__pk'))[:1]),
        )
        .order_by('loaded_at', 'id')
    )

    counts = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    point_names = {}
    point_ids = {}
    source_counts = [0, 0]
    source_trip_ids = [[], []]
    source_event_ids = [[], []]
    source_trip_facts = [[], []]
    volume_totals = [0, 0]
    unclassified_counts = [0, 0]
    unknown_point_counts = [0, 0]

    for trip in trips:
        if _repeats_previous_passive_load(trip):
            continue
        bucket = 0 if trip.loaded_at < current_start else 1
        source_counts[bucket] += 1
        source_trip_ids[bucket].append(trip.pk)
        if trip.load_source_event_id:
            source_event_ids[bucket].append(trip.load_source_event_id)
        volume_totals[bucket] += trip.volume_m3 or 0

        # assigned_dump_point is the immutable destination captured when the
        # Excavator operator sends the truck. The mutable dump_point and the
        # driver's actual_dump_point are never used as a silent replacement.
        point = trip.assigned_dump_point
        point_key = str(point.pk) if point else 'unknown'
        point_names[point_key] = point.name if point else 'Точка не определена'
        point_ids[point_key] = point.pk if point else None
        if point is None:
            unknown_point_counts[bucket] += 1

        fleet_code = _fleet_code(trip)
        source_trip_facts[bucket].append({
            'server_trip_id': trip.pk,
            'event_id': trip.load_source_event_id,
            'dump_point_id': point_ids[point_key],
            'fleet_code': fleet_code,
            'volume_m3': str(trip.volume_m3) if trip.volume_m3 is not None else None,
        })
        if fleet_code == 'unknown':
            unclassified_counts[bucket] += 1
            continue
        counts[point_key][fleet_code][bucket] += 1

    ordered_point_keys = sorted(
        point_names,
        key=lambda key: (key == 'unknown', point_names[key].casefold(), key),
    )
    period_specs = (
        ('current', 'Текущий час', current_start, local_now, 1),
        ('previous', 'Предыдущий час', previous_start, current_start, 0),
    )
    downtime_events = (
        DowntimeEvent.objects
        .filter(
            equipment=excavator,
            started_at__lt=captured_at,
        )
        .filter(Q(ended_at__isnull=True) | Q(ended_at__gt=previous_start))
        .select_related('reason')
        .order_by('reason__sort_order', 'reason__name', 'reason_id', 'started_at', 'id')
    )
    downtime_seconds = defaultdict(lambda: [0, 0])
    downtime_intervals = [[], []]
    downtime_reasons = {}
    period_windows = (
        (previous_start, current_start),
        (current_start, captured_at),
    )
    for event in downtime_events:
        event_end = min(event.ended_at or captured_at, captured_at)
        downtime_reasons[event.reason_id] = {
            'reason_id': event.reason_id,
            'reason': event.reason.name,
            'sort_order': event.reason.sort_order,
        }
        for bucket, (period_start, period_end) in enumerate(period_windows):
            overlap_start = max(event.started_at, period_start)
            overlap_end = min(event_end, period_end)
            overlap_seconds = max(0, int((overlap_end - overlap_start).total_seconds()))
            downtime_seconds[event.reason_id][bucket] += overlap_seconds
            if overlap_seconds:
                downtime_intervals[bucket].append({
                    'id': event.pk,
                    'reason_id': event.reason_id,
                    'reason': event.reason.name,
                    'started_at': event.started_at.isoformat(),
                    'ended_at': event.ended_at.isoformat() if event.ended_at else '',
                })

    ordered_downtime_reason_ids = sorted(
        downtime_reasons,
        key=lambda reason_id: (
            downtime_reasons[reason_id]['sort_order'],
            downtime_reasons[reason_id]['reason'].casefold(),
            reason_id,
        ),
    )
    hours = []
    for code, title, start, end, bucket in period_specs:
        rows = []
        belaz_total = 0
        nhl_total = 0
        for point_key in ordered_point_keys:
            belaz_count = counts[point_key]['belaz'][bucket]
            nhl_count = counts[point_key]['nhl'][bucket]
            if not (belaz_count or nhl_count):
                continue
            rows.append({
                'dump_point_id': point_ids[point_key],
                'dump_point': point_names[point_key],
                'belaz': belaz_count,
                'nhl': nhl_count,
            })
            belaz_total += belaz_count
            nhl_total += nhl_count

        downtime_rows = []
        downtime_total_seconds = 0
        for reason_id in ordered_downtime_reason_ids:
            duration_seconds = downtime_seconds[reason_id][bucket]
            if duration_seconds <= 0:
                continue
            downtime_total_seconds += duration_seconds
            downtime_rows.append({
                'reason_id': reason_id,
                'reason': downtime_reasons[reason_id]['reason'],
                'duration_seconds': duration_seconds,
                'duration_label': _duration_label(duration_seconds),
            })

        hours.append({
            'code': code,
            'title': title,
            'period': {
                'start': start.isoformat(),
                'end': end.isoformat(),
                'label': _period_label(start, end),
            },
            'rows': rows,
            'totals': {
                'belaz': belaz_total,
                'nhl': nhl_total,
                'trip_count': belaz_total + nhl_total,
            },
            'source_trip_count': source_counts[bucket],
            'volume_m3': str(volume_totals[bucket]),
            'source_trip_ids': source_trip_ids[bucket],
            'source_event_ids': source_event_ids[bucket],
            'source_trip_facts': source_trip_facts[bucket],
            'unclassified_trip_count': unclassified_counts[bucket],
            'is_empty': source_counts[bucket] == 0,
            'downtime_intervals': downtime_intervals[bucket],
            'downtimes': {
                'rows': downtime_rows,
                'total_seconds': downtime_total_seconds,
                'total_label': _duration_label(downtime_total_seconds),
                'is_empty': not downtime_rows,
            },
        })

    return {
        'schema_version': 2,
        'version': snapshot_version,
        'generated_at': captured_at.isoformat(),
        'freshness_label': f'Данные на {local_now:%H:%M}',
        'excavator': {
            'id': excavator.pk,
            'name': excavator.garage_number,
        },
        'work_date': formats.date_format(local_now.date(), 'j E'),
        'hours': hours,
        'data_quality': {
            'unclassified_trip_count': sum(unclassified_counts),
            'unknown_dump_point_trip_count': sum(unknown_point_counts),
            'complete': not any(unclassified_counts) and not any(unknown_point_counts),
        },
    }

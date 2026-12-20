"""Отгрузки одного экскаватора за производственную смену диспетчерского пульта."""

from collections import Counter, defaultdict
from decimal import Decimal

from django.db.models.functions import Coalesce

from .dispatcher_dashboard_projection import dispatcher_equipment_sort_key
from .dispatcher_downtime_projection import (
    dispatcher_downtime_timeline, format_dispatcher_datetime, format_dispatcher_downtime_duration,
)
from .manual_loading import dispatcher_dump_card_deadline
from .models import OPEN_TRIP_STATUSES, TripStatus


def _truck_totals(truck, trips, points, format_number):
    counts = Counter(row['destination'] for row in trips)
    durations = [row['travel_seconds'] for row in trips if row['travel_seconds'] is not None]
    volumes = [row['volume_m3'] for row in trips if row['volume_m3'] is not None]
    return {
        'id': truck.pk,
        'truck': truck.garage_number,
        'counts': [counts[name] for name, _ in points],
        'total': len(trips),
        'completed': sum(row['status_code'] == TripStatus.COMPLETED for row in trips),
        'in_transit': sum(row['moving'] for row in trips),
        'volume': format_number(sum(volumes)) if volumes else '',
        'average': format_dispatcher_downtime_duration(sum(durations) / len(durations)) if durations else '',
    }


def dispatcher_excavator_report(equipment, loads, *, plan, start, end, now, open_shifts, format_number):
    # Берём те же погрузки, что и на плитке комплекса. Назначение самосвала
    # сегодня может быть уже другим, в том числе после свободного ковша.
    trips = (
        loads.filter(excavator=equipment)
        .select_related('truck', 'rock_type', 'dump_point', 'actual_dump_point', 'assigned_dump_point',
                        'driver_control_shift')
        .only(
            'truck__garage_number', 'rock_type__name', 'dump_point__name',
            'actual_dump_point__name', 'assigned_dump_point__name', 'volume_m3',
            'created_at', 'loaded_at', 'completed_at', 'status',
            'load_time_source', 'driver_participation_recorded', 'driver_control_shift__closed_at',
        )
        .order_by(Coalesce('loaded_at', 'created_at').desc(), '-pk')
    )
    return excavator_report_from_trips(
        equipment, trips, plan=plan, start=start, end=end, now=now,
        open_shifts=open_shifts, format_number=format_number,
    )


def excavator_report_from_trips(equipment, trips, *, plan, start, end, now, open_shifts, format_number,
                                downtime_events=None):
    """Общий отчёт по уже отобранным рейсам одного экскаватора, от новых к старым."""
    by_truck = defaultdict(list)
    destinations = Counter()
    rock_counts = Counter()
    rock_volumes = Counter()
    rows = []
    for trip in trips:
        # После выгрузки приоритет имеет факт, до неё — задание.
        done = trip.status == TripStatus.COMPLETED
        point = trip.actual_dump_point or trip.assigned_dump_point or trip.dump_point
        destination = point.name
        rock = trip.rock_type.name
        destinations[destination] += 1
        rock_counts[rock] += 1
        if trip.volume_m3 is not None:
            rock_volumes[rock] += trip.volume_m3
        # У ручного рейса может быть только время записи. Оно не даёт времени в пути.
        seconds = None
        if done and trip.loaded_at and trip.completed_at and trip.completed_at > trip.loaded_at:
            seconds = (trip.completed_at - trip.loaded_at).total_seconds()
        moving = False
        if trip.status in OPEN_TRIP_STATUSES:
            deadline = dispatcher_dump_card_deadline(trip, has_driver_shift=trip.truck_id in open_shifts)
            moving = deadline is None or deadline > now
        row = {
            'truck_id': trip.truck_id,
            'truck': trip.truck.garage_number,
            'loaded': format_dispatcher_datetime(trip.loaded_at or trip.created_at),
            'recorded_only': not trip.loaded_at,
            'unloaded': format_dispatcher_datetime(trip.completed_at) if done else '',
            'travel_seconds': seconds,
            'duration': format_dispatcher_downtime_duration(seconds) if seconds is not None else '',
            'destination': destination,
            'assigned': trip.assigned_dump_point.name if trip.assigned_dump_point_id
            and trip.assigned_dump_point_id != point.pk else '',
            'rock': rock,
            'volume_m3': trip.volume_m3,
            'moving': moving,
            'status': 'В пути' if moving else 'Разгружен' if done else 'Без подтверждения',
            'status_code': trip.status,
        }
        by_truck[trip.truck].append(row)
        rows.append(row)

    points = destinations.most_common()
    fleet = [
        _truck_totals(truck, by_truck[truck], points, format_number)
        for truck in sorted(by_truck, key=dispatcher_equipment_sort_key)
    ]
    for row in rows:
        row['volume'] = format_number(row.pop('volume_m3'))
        del row['travel_seconds']
    # План привязан к смене машиниста. Её границы могут отличаться от смены на доске.
    gap = None
    if plan and plan['has_plan']:
        gap = plan['value'] - plan['fact_value']
    return {
        'plan_gap': format_number(abs(gap)) if gap is not None else '',
        'over_plan': gap is not None and gap < 0,
        'started': format_dispatcher_datetime(start),
        'ended': format_dispatcher_datetime(end),
        'trips': rows,
        'trucks': fleet,
        'completed': sum(truck['completed'] for truck in fleet),
        'in_transit': sum(truck['in_transit'] for truck in fleet),
        'destinations': [{'label': name, 'count': count} for name, count in points],
        'volume': format_number(sum(rock_volumes.values(), Decimal('0'))),
        'rocks': [
            {'label': name, 'count': rock_counts[name], 'volume': format_number(rock_volumes.get(name))}
            for name in sorted(rock_counts, key=lambda name: (-rock_volumes[name], name))
        ],
        'downtimes': dispatcher_downtime_timeline(
            equipment, start=start, end=min(end, now), now=now, events=downtime_events,
        ),
    }

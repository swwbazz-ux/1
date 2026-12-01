"""Hourly volumes of the trips already included in the daily management totals."""

from bisect import bisect_right
from datetime import timedelta
from decimal import Decimal

from core.production_time import business_localtime, production_day_bounds, production_shift_bounds

from .management_shift_history import recorded_trip_action_times
from .shift_analytics import trip_report_volume


def _loading_profile(shifts, rows, equipment, start, end):
    if not rows or any('hours_key' not in row for row in rows):
        return None
    amounts = {}
    unplaced = 0
    missing_volume = 0
    for row in rows:
        for key, bucket in equipment[row['hours_key']].items():
            missing_volume += bucket['missing']
            if isinstance(key, int):
                amounts[key] = amounts.get(key, Decimal('0')) + bucket['volume']
            else:
                unplaced += bucket['count']
    hours = [{**hour, 'volume': amounts.get(hour['index'], Decimal('0'))}
             for shift in shifts for hour in shift['hours']]
    peak = max(hours, key=lambda hour: hour['volume'], default=None)
    if peak and peak['volume'] == 0:
        peak = None
    return {
        'hours': hours, 'peak': peak, 'unplaced': unplaced, 'missing_volume': missing_volume,
        'from_label': start.strftime('%d.%m %H:%M'), 'to_label': end.strftime('%d.%m %H:%M'),
    }


def equipment_hour_breakdown(date, as_of, sources, loads, completions, *, employee_scope=None):
    as_of = business_localtime(as_of)
    day_start, day_end = production_day_bounds(date)
    shifts = []
    starts = []
    for kind, label in (('day', 'Дневная смена'), ('night', 'Ночная смена')):
        start, end = production_shift_bounds(date, kind)
        shift = {'label': label, 'range': f'{start:%d.%m %H:%M} — {end:%d.%m %H:%M}', 'hours': []}
        cursor = start
        while cursor < end:
            next_hour = min(cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), end)
            if cursor <= as_of:
                shift['hours'].append({
                    'index': len(starts), 'label': cursor.strftime('%H:%M'), 'end': next_hour.strftime('%H:%M'),
                    'rollover': cursor.strftime('%d.%m') if cursor.date() != (cursor - timedelta(minutes=1)).date() else '',
                    'current': as_of < next_hour,
                })
            starts.append(cursor)
            cursor = next_hour
        shifts.append(shift)

    equipment = {}
    for source in sources:
        loading = source['key'] == 'loaded'
        if loading:
            records = [(trip.pk, trip.excavator_id, trip_report_volume(trip)) for trip in loads]
        else:
            records = [(trip['id'], trip['truck_id'], trip['volume_m3']) for trip in completions]
        clocks = recorded_trip_action_times([pk for pk, _, _ in records], loading=loading, employee_scope=employee_scope)
        by_machine = {}
        restricted = set()
        for pk, machine, volume in records:
            if pk not in clocks:
                restricted.add(machine)
                continue
            at = clocks[pk]
            if at is None:
                key = 'unknown'
            elif at < day_start or at >= day_end:
                key = 'outside'
            elif at > as_of:
                key = 'ahead'
            else:
                key = bisect_right(starts, at) - 1
            buckets = by_machine.setdefault(machine, {})
            bucket = buckets.setdefault(key, {'count': 0, 'volume': Decimal('0'), 'missing': 0})
            bucket['count'] += 1
            if volume is None:
                bucket['missing'] += 1
            else:
                bucket['volume'] += volume
        for row in source['rows']:
            machine = row['equipment_id']
            if machine in restricted or machine not in by_machine:
                row['card_url'] = ''
                continue
            key = f'{source["key"]}-{machine}'
            row['volume_unknown'] = all(bucket['missing'] == bucket['count'] for bucket in by_machine[machine].values())
            row['hours_key'] = key
            equipment[key] = by_machine[machine]

    return (
        {'shifts': shifts, 'as_of': as_of.strftime('%d.%m.%Y %H:%M'), 'equipment': equipment},
        _loading_profile(shifts, sources[0]['rows'], equipment, day_start, min(as_of, day_end)),
    )

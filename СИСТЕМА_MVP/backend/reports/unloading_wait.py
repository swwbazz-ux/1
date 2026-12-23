"""Форма заказчика по ожиданию разгрузки. Вход — минуты по смене и месту."""
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from shifts.models import ShiftType

from .dispatcher_shift_forms import natural_key, shift_meta


POINTS = ('ККД', 'СКДР')
SHIFTS = (ShiftType.DAY, ShiftType.NIGHT)


@dataclass(frozen=True)
class UnloadingWait:
    production_date: date
    shift: str
    point: str
    truck: str
    minutes: int


def _ratio(minutes, divisor, precision='0.01'):
    if not divisor:
        return None
    value = (Decimal(minutes) / divisor).quantize(Decimal(precision), rounding=ROUND_HALF_UP)
    return str(value).replace('.', ',')


def _point_totals(point, trucks):
    # Пустая выборка отличается от подтверждённого нулевого ожидания.
    count = sum(value > 0 for value in trucks.values())
    total = sum(trucks.values())
    return {
        'point': point,
        'count': count if trucks else None,
        'minutes': total if trucks else None,
        'hours': _ratio(total, 60, '0.1') if trucks else None,
        'avg_minutes': _ratio(total, count),
        'avg_hours': _ratio(total, 60 * count),
    }


def _shift_sheet(day, shift, by_point):
    # В итогах машина учитывается отдельно на каждой точке, в списке за смену — один раз.
    trucks = {truck for times in by_point.values() for truck, minutes in times.items() if minutes}
    ordered = sorted(trucks, key=lambda truck: (natural_key(truck.rpartition('№')[2]), truck))
    rows = [(truck, [by_point[point].get(truck) for point in POINTS]) for truck in ordered]
    # Разбиваем длинный список по вертикали, чтобы глаз шёл по номерам сверху вниз.
    columns = min(3, (len(rows) + 15) // 16) or 1
    size = (len(rows) + columns - 1) // columns
    return {
        'kind': shift,
        'meta': shift_meta(day, shift),
        'totals': [_point_totals(point, by_point[point]) for point in POINTS],
        'lists': [rows[i:i + size] for i in range(0, len(rows), size)] if rows else [[]],
    }


def build_unloading_wait_report(day, shift_type='', entries=()):
    """По одной строке на машину за смену, по одному столбцу на точку."""
    shifts = (shift_type,) if shift_type else SHIFTS
    groups = {shift: {point: Counter() for point in POINTS} for shift in shifts}
    for entry in entries:
        if entry.production_date != day or entry.shift not in shifts:
            continue
        truck = entry.truck.strip()
        if entry.point not in POINTS or not truck or entry.minutes < 0:
            raise ValueError('Проверьте точку разгрузки, самосвал и минуты ожидания.')
        groups[entry.shift][entry.point][truck] += entry.minutes
    return {
        'day': day,
        'has_data': any(times for points in groups.values() for times in points.values()),
        'shifts': [_shift_sheet(day, shift, groups[shift]) for shift in shifts],
    }

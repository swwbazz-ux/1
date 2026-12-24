"""Простои самосвалов по сменам. Ожидание разгрузки по точкам или ОФР."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Q
from django.utils import timezone

from core.production_time import production_shift_bounds
from downtimes.defaults import normalize_reason_name
from downtimes.driver_workflow import driver_downtime_required_dump_point_key
from downtimes.models import DowntimeEvent
from shifts.equipment_plan_groups import equipment_is_truck
from shifts.models import ShiftType

from .dispatcher_shift_forms import equipment_label, natural_key, shift_meta


POINTS = ('ККД', 'СКДР')
OFR = 'ОФР'
OFR_REASONS = {'ожидание фронта работ', 'отсутствие фронта работ', 'офр'}
SHIFTS = (ShiftType.DAY, ShiftType.NIGHT)


@dataclass(frozen=True)
class UnloadingWait:
    production_date: date
    shift: str
    point: str
    truck: str
    minutes: int | Decimal


def _application_waits(day, shifts, now, *, ofr):
    """Ожидания из журнала простоев, в том числе начатые в предыдущую смену."""
    windows = {shift: production_shift_bounds(day, shift) for shift in shifts}
    start = windows[shifts[0]][0]
    until = min(now, windows[shifts[-1]][1])
    if start >= until:
        return
    events = DowntimeEvent.objects.filter(
        Q(ended_at__isnull=True) | Q(ended_at__gt=start), started_at__lt=until,
    ).select_related('equipment__equipment_type', 'equipment__model', 'reason').order_by('started_at', 'pk')

    durations = defaultdict(timedelta)
    last_end = {}
    labels = {}
    for event in events:
        if ofr:
            # В справочнике «Ожидание фронта работ», в бланке заказчика «Отсутствие».
            if normalize_reason_name(event.reason.name).casefold() not in OFR_REASONS:
                continue
            point = OFR
        else:
            # У общего «Ожидания разгрузки» точка неизвестна. Маршрут мог уже измениться.
            point = driver_downtime_required_dump_point_key(event.reason).upper()
            if point not in POINTS:
                continue
        if not equipment_is_truck(event.equipment):
            continue
        labels[event.equipment_id] = equipment_label(event.equipment)
        for shift, (left, right) in windows.items():
            key = shift, point, event.equipment_id
            # События упорядочены по началу. Перекрывающиеся минуты учитываем один раз.
            first = max(event.started_at, last_end.get(key, left))
            last = min(event.ended_at or now, now, right)
            if first < last:
                durations[key] += last - first
                last_end[key] = last
    for (shift, point, equipment_id), duration in durations.items():
        seconds = int(duration.total_seconds())
        if seconds:
            yield UnloadingWait(day, shift, point, labels[equipment_id], Decimal(seconds) / 60)


def _ratio(minutes, divisor, precision='0.01'):
    if not divisor:
        return None
    value = (Decimal(minutes) / divisor).quantize(Decimal(precision), rounding=ROUND_HALF_UP)
    return str(value).replace('.', ',')


def _point_totals(point, trucks):
    count = sum(value > 0 for value in trucks.values())
    total = sum(trucks.values())
    return {
        'point': point,
        'count': count,
        'minutes': total,
        'hours': _ratio(total, 60, '0.1'),
        'avg_minutes': _ratio(total, count),
        'avg_hours': _ratio(total, 60 * count),
    }


def _shift_sheet(day, shift, by_point):
    # Итоги и колонки машин строим по одним точкам. Запись с нулём тоже считается данными.
    points = [point for point, times in by_point.items() if times]
    # В итогах машина учитывается отдельно на каждой точке, в списке за смену — один раз.
    trucks = {truck for times in by_point.values() for truck, minutes in times.items() if minutes}
    ordered = sorted(trucks, key=lambda truck: (natural_key(truck.rpartition('№')[2]), truck))
    rows = [(truck, [by_point[point].get(truck) for point in points]) for truck in ordered]
    # Разбиваем длинный список по вертикали, чтобы глаз шёл по номерам сверху вниз.
    columns = min(3, (len(rows) + 15) // 16) or 1
    size = (len(rows) + columns - 1) // columns
    return {
        'kind': shift,
        'meta': shift_meta(day, shift),
        'totals': [_point_totals(point, by_point[point]) for point in points],
        'lists': [rows[i:i + size] for i in range(0, len(rows), size)] if rows else [],
    }


def build_unloading_wait_report(day, shift_type='', entries=None, *, now=None, ofr=False):
    """Без отдельного набора данных используем журнал приложения. Источники не складываем."""
    shifts = (shift_type,) if shift_type else SHIFTS
    points = (OFR,) if ofr else POINTS
    from_app = entries is None
    if from_app:
        now = now or timezone.now()
        entries = _application_waits(day, shifts, now, ofr=ofr)
    groups = {shift: {point: Counter() for point in points} for shift in shifts}
    for entry in entries:
        if entry.production_date != day or entry.shift not in shifts:
            continue
        truck = entry.truck.strip()
        if entry.point not in (*POINTS, OFR) or not truck or entry.minutes < 0:
            raise ValueError('Проверьте вид простоя, самосвал и минуты.')
        if entry.point not in points:
            continue
        groups[entry.shift][entry.point][truck] += entry.minutes
    sheets = [_shift_sheet(day, shift, groups[shift]) for shift in shifts]
    return {
        'day': day,
        'ofr': ofr,
        'from_app': from_app,
        'as_of': now if from_app else None,
        'has_data': any(sheet['totals'] for sheet in sheets),
        'shifts': sheets,
    }

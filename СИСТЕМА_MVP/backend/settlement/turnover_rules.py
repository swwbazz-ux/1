"""Local watch calendar. Bed availability, site arrival and the bus are different events."""
from datetime import datetime, time, timedelta

from core.production_time import BUSINESS_TIME_ZONE, business_localtime

from . import turnover_shift, turnover_extensions


ARRIVAL_HOUR = 14
BUS_HOURS = (10, 22)


def stamp(value):
    return business_localtime(value).strftime('%Y-%m-%dT%H:%M')


def calendar(change):
    # A different (non-standard) watch requires an explicit decision by the clerk.
    if change.day != 14:
        return {}
    first = change - timedelta(days=1)

    def at(day, hour):
        return datetime.combine(day, time(hour), BUSINESS_TIME_ZONE)

    return {
        'night': (at(first, ARRIVAL_HOUR), at(first, 18), at(change, BUS_HOURS[0])),
        'day': (at(change, ARRIVAL_HOUR), at(change, 6), at(change, BUS_HOURS[1])),
    }


def clock_presets(active, following):
    """Offer the active watch's actual arrival dates, never dates from the other crew."""
    dates = []
    if active:
        dates = sorted({active.arrival_from.isoformat(), active.arrival_until.isoformat()})
    return {
        'dates': dates, 'arrival': f'{ARRIVAL_HOUR:02d}:00',
        'buses': [f'{hour:02d}:00' for hour in BUS_HOURS],
        'planned': following.arrival_until.isoformat() if active and following else '',
    }


def handover_choices(previous, earliest, finish, offer):
    """No clock is a statement of fact. Only list valid options within this overlap."""
    if offer:
        return [offer['release']]
    day = business_localtime(earliest).date()
    if day.day not in (13, 14):
        return []
    return [stamp(release) for _, release, _ in calendar(day.replace(day=14)).values()
            if earliest <= release <= finish and previous.starts_at < release]


def outgoing_shifts(ids, change, *, using='default'):
    """Only evidence for the final shift of this person, never the incoming bed label."""
    if not ids:
        return {}
    nights = turnover_shift.turnover_shifts(ids, change - timedelta(days=1), using=using)
    days = turnover_shift.turnover_shifts(ids, change, using=using)
    confirmed = {}
    for employee in ids:
        night = nights.get(employee) == 'night'
        day = days.get(employee) == 'day'
        if night != day:
            confirmed[employee] = 'night' if night else 'day'
    return confirmed


def handover_offer(previous, arrival, finish, *, using):
    """Offer the shift clock only within the actual overlap on the watch boundary."""
    date = business_localtime(arrival).date()
    if date.day not in (13, 14):
        return {}
    change = date.replace(day=14)
    shifts = calendar(change)
    if not change <= business_localtime(finish).date() <= change + timedelta(days=1):
        return {}
    employee = previous.resident.employee_id
    if employee in turnover_extensions.protected_employee_ids({employee}, change, using=using):
        return {'protected': True}
    shift = outgoing_shifts({employee}, change, using=using).get(employee)
    if not shift:
        return {}
    _, release, bus = shifts[shift]
    if not previous.starts_at < release <= finish:
        return {}
    return {'shift': shift, 'release': stamp(release), 'bus': stamp(bus)}

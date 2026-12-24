"""Local watch calendar. Bed availability, site arrival and the bus are different events."""
from datetime import datetime, time, timedelta

from core.production_time import BUSINESS_TIME_ZONE, business_localtime

from . import turnover_shift, turnover_extensions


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
        'night': (at(first, 14), at(first, 18), at(change, 10)),
        'day': (at(change, 14), at(change, 6), at(change, 22)),
    }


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

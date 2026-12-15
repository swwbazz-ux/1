"""Shared, read-only labels for recent hires and their first watch."""
from dataclasses import dataclass, replace
from datetime import date, timedelta

from django.db.models import F, Min, Q
from django.utils import timezone

from .models import Employee

NEW = 'Новенький'
NEW_FEMALE = 'Новенькая'
FIRST = 'Первая вахта'
# Both windows include their first calendar day.
HIRE_WINDOW = timedelta(days=45 - 1)
DEFAULT_WATCH_WINDOW = timedelta(days=30 - 1)


@dataclass(frozen=True)
class Newcomer:
    hired: date
    started: date | None = None
    ends: date | None = None
    waiting_label: str = NEW

    def label(self, on):
        if on < self.hired:
            return ''
        last_start = self.hired + HIRE_WINDOW
        if not self.started or on < self.started:
            return self.waiting_label if on <= last_start else ''
        # A long-serving employee's earliest recorded shift may be a later watch.
        if self.started > last_start:
            return ''
        return FIRST if on <= (self.ends or self.started + DEFAULT_WATCH_WINDOW) else ''


def first_watches(*, employee_ids=None, now=None):
    """Batch facts once. Never send this directory to the client."""
    from settlement.models import EmployeeBedOccupancy
    from shifts.models import EmployeeShift

    now = now or timezone.now()
    today = timezone.localdate(now)
    staff = Employee.objects.filter(
        is_active=True, employment_type=Employee.EmploymentType.STAFF,
        status__in=(Employee.Status.ACTIVE, Employee.Status.NOT_ACTIVATED),
        hired_at__lte=today,
    ).filter(Q(dismissed_at=None) | Q(dismissed_at__gt=today))
    if employee_ids is not None:
        staff = staff.filter(pk__in=employee_ids)
    people = {
        pk: Newcomer(hired, waiting_label=NEW_FEMALE if sex == Employee.Sex.FEMALE else NEW)
        for pk, hired, sex in staff.values_list('pk', 'hired_at', 'sex')
    }
    if not people:
        return people

    periods = {}

    def record(pk, start):
        person = people.get(pk)
        if person and person.hired <= start <= today and (not person.started or start < person.started):
            people[pk] = replace(person, started=start)

    # Even activated housing maps are plans. Only actual stays count.
    occupancies = EmployeeBedOccupancy.objects.filter(
        resident__employee_id__in=people.keys(), starts_at__lte=now, settled_at__lte=now,
        starts_at__date__gte=F('resident__employee__hired_at'),
    ).exclude(assignment_type=EmployeeBedOccupancy.AssignmentType.PROPOSED)
    shifts = EmployeeShift.objects.filter(
        employee_id__in=people.keys(), opened_at__lte=now, opened_at__date__gte=F('employee__hired_at'),
    )
    # Group in SQL. A second shift or a room change must never restart the clock.
    for events, key, field in (
        (occupancies, 'resident__employee_id', 'starts_at'),
        (shifts, 'employee_id', 'opened_at'),
    ):
        facts = events.order_by().values(key, 'watch_period__starts_on', 'watch_period__ends_on').annotate(
            first_at=Min(field),
        )
        for fact in facts:
            pk, day = fact[key], timezone.localdate(fact['first_at'])
            record(pk, day)
            first, last = fact['watch_period__starts_on'], fact['watch_period__ends_on']
            if first and first <= day <= last:
                periods.setdefault(pk, []).append((first, last))
    for pk, dates in periods.items():
        person = people[pk]
        if person.started:
            end = min((end for start, end in dates if start <= person.started <= end), default=None)
            people[pk] = replace(person, ends=end)
    return people


def newcomer_labels(*, employee_ids=None, on=None, now=None):
    now = now or timezone.now()
    on = on or timezone.localdate(now)
    people = first_watches(employee_ids=employee_ids, now=now)
    return {pk: person.label(on) for pk, person in people.items()}


def label_for(people, employee_id, *, on=None, response=None):
    person = people.get(employee_id)
    if not person:
        return ''
    if response:
        if response.intent == 'arrival':
            on = response.arrival_on
        elif response.intent == 'departure':
            on = response.departure_on
    return person.label(on or timezone.localdate())

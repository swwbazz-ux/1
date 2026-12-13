"""Назначения на две постоянные должности заместителей начальника участка."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .excavator_machine_access import personnel_only
from .models import DeputySeat, Employee
from .protected_cards import raise_protected


SEATS = {
    'a': ('Зам. нач. участка №1', ('1', '2')),
    'b': ('Зам. нач. участка №2', ('3', '4')),
}


def seat_scope(seat):
    return SEATS.get(seat, ('', ()))[1]


def seat_label(seat):
    return SEATS.get(seat, ('', ()))[0]


def _active_employees():
    day = timezone.localdate()
    return personnel_only(Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE)).filter(
        Q(hired_at__isnull=True) | Q(hired_at__lte=day),
        Q(dismissed_at__isnull=True) | Q(dismissed_at__gte=day),
    )


def employee_seat(employee):
    if employee is None or employee.pk is None:
        return ''
    return _active_employees().filter(pk=employee.pk).values_list('deputy_seat__code', flat=True).first() or ''


def can_hold_seat(employee_id):
    return _active_employees().filter(pk=employee_id).exists()


def eligible_seat_holder_ids(employee_ids):
    return set(_active_employees().filter(pk__in=employee_ids).values_list('pk', flat=True))


def seat_holder(seat):
    if seat not in SEATS:
        return None
    return _active_employees().filter(deputy_seat__code=seat).first()


def seat_rows():
    return tuple(DeputySeat.objects.select_related('employee').order_by('code'))


def seat_revision(rows):
    return '|'.join(f'{row.code}:{row.revision}:{row.employee_id or 0}' for row in rows)


def _raise_stale():
    raise ValidationError('Назначения заместителей изменились. Обновите карточку и повторите.', code='stale_deputy_seat')


@transaction.atomic
def change_employee_seat(*, employee_id, seat, expected_revision, actor_id=None):
    if seat != '' and seat not in SEATS:
        raise ValidationError('Выберите должность заместителя из списка.')
    # Dismissal locks the employee before its trigger clears the seat. Keep this same order
    # for replacements and lock both affected people by primary key.
    occupant_id = DeputySeat.objects.filter(pk=seat).values_list('employee_id', flat=True).first() if seat else None
    # Existing cards can be referenced by a new housing map while assigning a seat.
    # A non-key lock serializes HR updates and still permits those foreign-key checks.
    people_to_lock = Employee.objects.select_for_update(no_key=True).filter(
        pk__in=[employee_id, occupant_id],
    ).order_by('pk')
    employees = {employee.pk: employee for employee in people_to_lock}
    rows = tuple(DeputySeat.objects.select_for_update().order_by('code'))
    if {row.code for row in rows} != SEATS.keys() or expected_revision != seat_revision(rows):
        _raise_stale()
    candidate = employees.get(employee_id)
    if candidate is None:
        raise ValidationError('Карточка сотрудника больше не доступна.')
    target = next((row for row in rows if row.code == seat), None)
    if target and target.employee_id != occupant_id:
        _raise_stale()
    for employee in employees.values():
        if employee.is_protected and employee.pk != actor_id:
            raise_protected()
    if target and not can_hold_seat(employee_id):
        raise ValidationError('Назначить на должность можно только действующего сотрудника.')
    current = next((row for row in rows if row.employee_id == employee_id), None)
    if current == target:
        return
    if current:
        current.employee_id = None
        current.revision += 1
        current.save(update_fields=['employee', 'revision'])
    if target:
        target.employee_id = employee_id
        target.revision += 1
        target.save(update_fields=['employee', 'revision'])

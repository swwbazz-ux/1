"""Off-equipment statuses share the employee lock with crew publication."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from core.models import bump_operational_state
from shifts.models import EmployeeShift
from users.models import AdminActionLog, Employee, EmployeeAccess
from users.work_profiles import PRODUCTION_APP_ROLE_CODES

from .models import AssignmentStatus, CrewOffEquipment, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment, OffEquipmentStatus


BLOCKING_STATUSES = (OffEquipmentStatus.OTHER_WORK, OffEquipmentStatus.SUSPENDED)


def off_equipment_workers(work_date, entry_ids, *, assigned_employee_id=None):
    legacy_production_access = EmployeeAccess.objects.filter(
        employee_id=OuterRef('pk'), role__code__in=PRODUCTION_APP_ROLE_CODES,
        role__is_active=True, is_active=True, status=EmployeeAccess.Status.ACTIVATED,
    )
    return Employee.objects.filter(
        Employee.work_eligibility_q(work_date), is_active=True, status=Employee.Status.ACTIVE,
    ).filter(
        Q(personnel_position__requires_equipment=True)
        | Q(base_specialization__equipment_type__isnull=False)
        | Q(work_category__in=[Employee.WorkCategory.DRIVER, Employee.WorkCategory.EXCAVATOR_OPERATOR])
        | (Q(personnel_position__isnull=True) & Exists(legacy_production_access))
        | Q(pk__in=entry_ids)
        | Q(pk=assigned_employee_id),
    )


def off_equipment_on(work_date, *, employee_ids=None, include_reserve=True):
    latest = CrewOffEquipment.objects.filter(
        employee_id=OuterRef('employee_id'), work_date__lte=work_date,
    ).order_by('-work_date').values('pk')[:1]
    entries = CrewOffEquipment.objects.filter(pk=Subquery(latest))
    if employee_ids is not None:
        entries = entries.filter(employee_id__in=employee_ids)
    valid = Q(work_date=work_date, status=OffEquipmentStatus.OTHER_WORK) | Q(status=OffEquipmentStatus.SUSPENDED)
    if include_reserve:
        from .reserve_period import reserve_ids_on
        valid |= Q(status=OffEquipmentStatus.RESERVE, pk__in=reserve_ids_on(entries, work_date))
    return entries.filter(valid)


def blocked_off_equipment_ids(work_date):
    return set(off_equipment_on(work_date, include_reserve=False).values_list('employee_id', flat=True))


def validate_off_equipment_assignment(work_date, employee_ids):
    blocked = (
        off_equipment_on(work_date, employee_ids=employee_ids, include_reserve=False)
        .filter(status__in=BLOCKING_STATUSES).select_related('employee').order_by('employee_id').first()
    )
    if blocked:
        raise ValidationError(
            f'{blocked.employee.full_name}: {blocked.get_status_display()}. '
            'Снимите отметку во вкладке «Без техники» перед назначением.',
            code='crew_off_equipment',
        )


def booked_on_equipment_ids(work_date, *, include_drafts=False, employee_id=None):
    slot_statuses = [CrewPlanStatus.PUBLISHED]
    if include_drafts:
        slot_statuses.append(CrewPlanStatus.DRAFT)
    slots = CrewPlanSlot.objects.filter(plan__work_date=work_date, plan__status__in=slot_statuses)
    assignments = EquipmentAssignment.objects.within_watch().filter(
        status__in=[AssignmentStatus.PENDING, AssignmentStatus.ACCEPTED], ended_at__isnull=True,
    )
    shifts = EmployeeShift.objects.filter(closed_at__isnull=True, equipment__isnull=False)
    if employee_id is not None:
        slots = slots.filter(Q(employee_id=employee_id) | Q(secondary_employee_id=employee_id) | Q(reported_employee_id=employee_id))
        return {employee_id} if (
            slots.exists() or assignments.filter(employee_id=employee_id).exists() or shifts.filter(employee_id=employee_id).exists()
        ) else set()
    booked = {person for slot in slots.values_list('employee_id', 'secondary_employee_id', 'reported_employee_id')
              for person in slot if person is not None}
    booked.update(assignments.values_list('employee_id', flat=True))
    booked.update(shifts.values_list('employee_id', flat=True))
    return booked


@transaction.atomic
def publish_off_equipment(*, employee_id, work_date, status, shift_type, location, actor, validate_employee, expected_version):
    employee = Employee.objects.select_for_update().get(pk=employee_id)
    validate_employee(employee)
    previous = off_equipment_on(work_date, employee_ids=[employee.pk]).first()
    if expected_version != (previous.updated_at.isoformat() if previous else ''):
        raise ValidationError('Статус уже изменился. Обновите список и повторите действие.')
    if previous and previous.status == OffEquipmentStatus.SUSPENDED and status not in {
        OffEquipmentStatus.SUSPENDED, OffEquipmentStatus.CLEARED,
    }:
        raise ValidationError('Сначала подтвердите возврат сотрудника к управлению техникой.')
    if status != OffEquipmentStatus.CLEARED and booked_on_equipment_ids(
        work_date, include_drafts=True, employee_id=employee.pk,
    ):
        raise ValidationError('Сначала снимите сотрудника с техники и опубликуйте расстановку.')
    if status == OffEquipmentStatus.CLEARED and not previous:
        return
    if status == OffEquipmentStatus.RESERVE:
        from .reserve import _profession, validate_carried_seats
        from .reserve_period import reserve_snapshot
        if EmployeeShift.objects.filter(employee=employee, closed_at__isnull=True).exists():
            raise ValidationError('У сотрудника открыта смена. Сначала завершите её.')
        validate_carried_seats(work_date, employee.pk)
        shift_type = location = ''
        if previous and previous.status == OffEquipmentStatus.RESERVE and not previous.shift_type and not previous.location:
            return
        snapshot = reserve_snapshot(employee, work_date)
        snapshot['profession'] = _profession(employee)
    if previous and previous.work_date == work_date and (
        previous.status, previous.shift_type, previous.location
    ) == (status, shift_type, location):
        return
    entry, _ = CrewOffEquipment.objects.update_or_create(
        work_date=work_date, employee=employee,
        defaults={'status': status, 'shift_type': shift_type, 'location': location, 'updated_by': actor},
    )
    AdminActionLog.objects.create(
        actor=actor, action='Заместитель начальника: обновлён статус без техники',
        action_code='crew_off_equipment_published', object_type='CrewOffEquipment', object_id=str(entry.pk),
        object_repr=str(employee), old_value=previous.get_status_display() if previous else '',
        new_value=entry.get_status_display(),
        undo_payload=({'reserve': {**snapshot, 'version': entry.updated_at.isoformat()}}
                      if status == OffEquipmentStatus.RESERVE else {}),
    )
    bump_operational_state(
        'CrewOffEquipment:published', event_type='personnel_assignment_changed',
        object_type='CrewOffEquipment', object_id=entry.pk, payload={'employee_ids': [employee.pk]},
    )


def clear_assigned_reserves(work_date, employee_ids, actor, *, effective_at=None):
    # Publication already holds employee locks. Never overwrite the previous day's history.
    reserves = list(off_equipment_on(work_date, employee_ids=employee_ids).filter(status=OffEquipmentStatus.RESERVE))
    if not reserves:
        return
    today = [row for row in reserves if row.work_date == work_date]
    stamp = timezone.now()
    CrewOffEquipment.objects.filter(pk__in=[row.pk for row in today]).update(
        status=OffEquipmentStatus.CLEARED, shift_type='', location='', updated_by=actor, updated_at=stamp,
    )
    carried = CrewOffEquipment.objects.bulk_create([
        CrewOffEquipment(work_date=work_date, employee_id=row.employee_id, status=OffEquipmentStatus.CLEARED,
                         updated_by=actor)
        for row in reserves if row.work_date < work_date
    ])
    # A second reserve entry on the same day reuses this row. Keep the exact
    # assignment instant in the journal, in the caller's publication transaction.
    AdminActionLog.objects.bulk_create([
        AdminActionLog(
            actor=actor, action='Выход из резерва при назначении на технику',
            action_code='crew_off_equipment_published', object_type='CrewOffEquipment', object_id=str(row.pk),
            old_value=OffEquipmentStatus.RESERVE.label, new_value=OffEquipmentStatus.CLEARED.label,
            undo_payload={'reserve_ended_at': (effective_at or stamp).isoformat()},
        ) for row in today + carried
    ])

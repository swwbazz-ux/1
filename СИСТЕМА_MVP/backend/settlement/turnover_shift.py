"""Смена уходящего сотрудника на дату работы, включая уже закрытые смены."""

from collections import defaultdict

from django.db.models import Exists, F, OuterRef, Q

from assignments.models import (
    AssignmentStatus, CrewPlan, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment, OffEquipmentStatus,
)
from assignments.off_equipment import off_equipment_on
from core.production_time import assigned_shift_open_bounds, production_shift_bounds
from shifts.models import EmployeeShift, ShiftType


def _carried_assignments(ids, work_date, using):
    """Use a prior publication only where it still covered the requested shift."""
    published = CrewPlan.objects.using(using).filter(
        role_id=OuterRef('role_id'), work_date=work_date, status=CrewPlanStatus.PUBLISHED,
    )
    active = Q()
    for shift in ShiftType:
        start, _ = production_shift_bounds(work_date, shift)
        active |= (
            Q(shift_type=shift, accepted_at__lte=start)
            & (Q(ended_at__isnull=True) | Q(ended_at__gt=start))
            & (Q(planned_ends_at__isnull=True) | Q(planned_ends_at__gt=start))
        )
    return EquipmentAssignment.objects.using(using).filter(
        active, ~Exists(published), employee_id__in=ids,
        status=AssignmentStatus.ACCEPTED, shift__isnull=True,
        source_kind=EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN,
        source_crew_plan_slot__plan__status=CrewPlanStatus.PUBLISHED,
        source_crew_plan_slot__plan__work_date__lt=work_date,
        source_crew_plan_slot__plan__role_id=F('role_id'),
        source_crew_plan_slot__employee_id=F('employee_id'),
        source_crew_plan_slot__shift_type=F('shift_type'),
        source_crew_plan_slot__equipment_id=F('equipment_id'),
    ).order_by().values_list('employee_id', 'shift_type')


def turnover_shifts(employee_ids, work_date, *, using='default') -> dict[int, str]:
    """Return only unambiguous work shifts. Missing entries need clerk review.

    Work dates belong to the outgoing crew. Current map values, housing drafts
    and the time printed on the bus schedule cannot establish a past shift.
    """
    ids = set(employee_ids) - {None}
    if not ids:
        return {}
    evidence = defaultdict(set)
    windows = Q()
    for shift in ShiftType:
        start, end = assigned_shift_open_bounds(work_date, shift)
        windows |= Q(shift_type=shift, opened_at__gte=start, opened_at__lt=end)
    worked = EmployeeShift.objects.using(using).filter(windows, employee_id__in=ids)
    for employee_id, shift in worked.order_by().values_list('employee_id', 'shift_type'):
        evidence[employee_id].add(shift)

    slots = CrewPlanSlot.objects.using(using).filter(
        Q(employee_id__in=ids) | Q(secondary_employee_id__in=ids) | Q(reported_employee_id__in=ids),
        plan__work_date=work_date, plan__status=CrewPlanStatus.PUBLISHED,
    )
    for shift, primary, secondary, reported in slots.order_by().values_list(
        'shift_type', 'employee_id', 'secondary_employee_id', 'reported_employee_id',
    ):
        for employee_id in (primary, secondary, reported):
            if employee_id in ids:
                evidence[employee_id].add(shift)

    for employee_id, shift in _carried_assignments(ids, work_date, using):
        evidence[employee_id].add(shift)

    off = off_equipment_on(work_date, employee_ids=ids, include_reserve=False).using(using)
    for employee_id, status, shift in off.values_list('employee_id', 'status', 'shift_type'):
        evidence[employee_id].add(shift if status == OffEquipmentStatus.OTHER_WORK else None)

    return {pk: next(iter(shifts)) for pk, shifts in evidence.items()
            if len(shifts) == 1 and shifts.issubset(ShiftType.values)}

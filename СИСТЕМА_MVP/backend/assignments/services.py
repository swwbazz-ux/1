from dataclasses import dataclass
from datetime import datetime, timedelta

import hashlib
import logging
import os
from pathlib import Path
import threading
import tempfile
import time

from django.core.exceptions import ValidationError
from django.core.files import locks
from django.db import IntegrityError, connection, transaction
from django.db.models import Exists, F, Max, OuterRef, Q
from django.utils import timezone

logger = logging.getLogger(__name__)

from core.models import bump_operational_state, lock_production_state
from core.production_time import production_day_bounds, production_shift_bounds
from core.production_time import production_work_date as contract_production_work_date
from references.models import Equipment
from shifts.models import EmployeeShift
from trips.free_bucket import active_free_bucket_acceptance_for_truck, cancel_free_bucket_for_applied_assignment
from users.models import AdminActionLog, Employee, EmployeeAccess, Role, TemporaryWorkTransfer
from users.work_profiles import (
    PRODUCTION_APP_ROLE_CODES, app_role_matches_profile,
    active_specializations_for_positions, effective_specialization, effective_specializations_by_employee_id,
    eligible_employee_ids_for_work_role, employee_has_effective_access_role, legacy_work_category_for_specialization,
)
from .crew_categories import AUXILIARY_CATEGORIES, CATEGORY_LABELS, SECONDARY_SEATS, is_tractor, legacy_haul_profile
from .off_equipment import blocked_off_equipment_ids, clear_assigned_reserves, off_equipment_on, validate_off_equipment_assignment

from .complex_transfer import invalidate_complex_transfer
from .models import (
    AssignmentStatus,
    CrewPlan,
    CrewPlanSlot,
    CrewPlanStatus,
    EquipmentAssignment,
    HaulAssignment,
    HaulAssignmentAction,
    HaulAssignmentHandoff,
    HaulAssignmentHandoffStatus,
    OffEquipmentStatus,
    WorkShiftType,
)


HAUL_ASSIGNMENT_DELAY = timedelta(minutes=5)
HAUL_ASSIGNMENT_ZERO_DELAY_TRUCKS = frozenset({'ТЕСТ-1'})
WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES = {
    'driver': 'Самосвал',
    'excavator_operator': 'Экскаватор',
}
CREW_PLAN_ROLE_CODES = frozenset(CATEGORY_LABELS)


def haul_assignment_effective_at(truck, now):
    """Оставляет штатную паузу всем, кроме явно названной тестовой машины."""
    garage_number = str(getattr(truck, 'garage_number', '') or '').strip().upper()
    delay = (
        timedelta(0)
        if garage_number in HAUL_ASSIGNMENT_ZERO_DELAY_TRUCKS
        else HAUL_ASSIGNMENT_DELAY
    )
    return now + delay
CREW_SLOT_POSITION_PRIMARY = 'primary'
CREW_SLOT_POSITION_SECONDARY = 'secondary'
CREW_SLOT_POSITIONS = frozenset({
    CREW_SLOT_POSITION_PRIMARY,
    CREW_SLOT_POSITION_SECONDARY,
})


def _bulk_create_published_plan_assignments(assignments):
    assignments = list(assignments)
    for assignment in assignments:
        if (
            assignment.source_kind
            != EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN
            or assignment.source_crew_plan_slot_id is None
        ):
            raise ValidationError(
                'Публикация может создавать только назначения с точным официальным источником.',
                code='invalid_published_assignment_provenance',
            )
        assignment.full_clean()
    with transaction.atomic():
        return EquipmentAssignment._base_manager.bulk_create(assignments)


def production_work_date(now=None):
    """Return the date of the 07:00–07:00 production day."""
    return contract_production_work_date(now)


def _crew_plan_role(role):
    if isinstance(role, Role):
        resolved = role
    else:
        try:
            resolved = Role.objects.get(code=str(role or ''))
        except Role.DoesNotExist as error:
            raise ValidationError('Рабочая роль не найдена.', code='invalid_role') from error
    if resolved.code not in CREW_PLAN_ROLE_CODES:
        raise ValidationError('Для этой роли планирование экипажей не поддерживается.', code='invalid_role')
    if not resolved.is_active:
        raise ValidationError('Рабочая роль неактивна.', code='inactive_role')
    return resolved


def _crew_plan_instance(plan, *, for_update=False):
    plan_id = plan.pk if isinstance(plan, CrewPlan) else plan
    queryset = CrewPlan.objects.select_related('role')
    if for_update:
        queryset = queryset.select_for_update()
    try:
        return queryset.get(pk=plan_id)
    except CrewPlan.DoesNotExist as error:
        raise ValidationError('План расстановки не найден.', code='plan_not_found') from error


def _locked_deputy_publish_access(*, actor_access, actor):
    """Lock and verify the exact server-side deputy access before publication."""
    access_id = getattr(actor_access, 'pk', actor_access)
    try:
        access_snapshot = EmployeeAccess.objects.filter(pk=access_id).values(
            'pk', 'employee_id',
        ).get()
    except (EmployeeAccess.DoesNotExist, TypeError, ValueError) as error:
        raise ValidationError(
            'Активный доступ заместителя не найден.',
            code='deputy_access_required',
        ) from error
    locked_employee = Employee.objects.select_for_update().get(
        pk=access_snapshot['employee_id'],
    )
    access = (
        EmployeeAccess.objects.select_related('role')
        .select_for_update(of=('self',))
        .get(pk=access_snapshot['pk'])
    )
    actor_id = getattr(actor, 'pk', actor)
    if (
        access.employee_id != locked_employee.pk
        or actor_id not in (None, locked_employee.pk)
        or not access.is_active
        or access.status in {
            EmployeeAccess.Status.BLOCKED,
            EmployeeAccess.Status.DEACTIVATED,
        }
        or not locked_employee.is_active
        or locked_employee.status != Employee.Status.ACTIVE
        or not access.role.is_active
        or access.role.code != 'deputy_mining_manager'
    ):
        raise ValidationError(
            'Активный доступ заместителя не найден.',
            code='deputy_access_required',
        )
    return locked_employee, access


def _validate_current_crew_plan(plan, *, allow_future=False):
    today = production_work_date()
    if plan.work_date < today or (plan.work_date > today and not allow_future):
        raise ValidationError(
            'Производственные сутки этого черновика уже завершены. Обновите страницу.',
            code='plan_work_date_closed',
        )


def _crew_plan_equipment(equipment):
    if isinstance(equipment, Equipment):
        return equipment
    try:
        return Equipment.objects.select_related(
            'equipment_type', 'model', 'contractor_organization'
        ).get(pk=equipment)
    except Equipment.DoesNotExist as error:
        raise ValidationError('Техника не найдена.', code='equipment_not_found') from error


def _crew_plan_employee(employee):
    if employee in (None, ''):
        return None
    if isinstance(employee, Employee):
        return employee
    try:
        return Employee.objects.get(pk=employee)
    except Employee.DoesNotExist as error:
        raise ValidationError('Сотрудник не найден.', code='employee_not_found') from error


def employee_matches_work_role(employee, role, *, infer_from_position=False):
    from users.excavator_machine_access import is_machine_actor

    if is_machine_actor(employee):
        return False
    category = AUXILIARY_CATEGORIES.get(role.code)
    if category:
        specialization = effective_specialization(employee, infer_from_position=infer_from_position)
        if role.code == 'crew_tractor' and legacy_haul_profile(employee, specialization):
            return employee_has_effective_access_role(employee, 'driver')
        return employee.contractor_access_is_valid() and category.accepts_profile(specialization)
    return employee_has_effective_access_role(
        employee, role.code, infer_from_position=infer_from_position,
    )


def eligible_crew_employee_ids(role_code):
    category = AUXILIARY_CATEGORIES.get(role_code)
    if not category:
        return eligible_employee_ids_for_work_role(role_code, infer_from_position=True)
    employees = Employee.objects.filter(
        Employee.work_eligibility_q(), is_active=True, status=Employee.Status.ACTIVE,
    ).select_related('base_specialization')
    profiles = effective_specializations_by_employee_id(employees, infer_from_position=True)
    eligible = {pk for pk, spec in profiles.items() if category.accepts_profile(spec)}
    if role_code == 'crew_tractor':
        legacy = {person.pk for person in employees if legacy_haul_profile(person, profiles[person.pk])}
        if legacy:
            eligible.update(legacy & eligible_employee_ids_for_work_role('driver'))
    return eligible


def is_excavator_assistant_specialization(specialization):
    return bool(
        specialization
        and specialization.is_active
        and specialization.code == 'assistant_excavator_operator'
    )


def secondary_employee_matches_work_role(employee, role):
    if SECONDARY_SEATS.get(role.code) == 'trainee':
        return employee_matches_work_role(employee, role, infer_from_position=True)
    if role.code == 'excavator_operator':
        return employee_matches_work_role(employee, role, infer_from_position=True) or is_excavator_assistant_specialization(
            effective_specialization(employee, infer_from_position=True),
        )
    return False


def crew_specialization_choices(employee, role, choices_by_position):
    if employee.base_specialization_id or employee.is_protected:
        return []
    choices = choices_by_position.get(employee.personnel_position_id, ())
    if len(choices) < 2:
        return []
    category = AUXILIARY_CATEGORIES.get(role.code)
    result = []
    for spec in choices:
        matches_primary = spec.code == category.specialization if category else spec.access_role_id == role.pk
        if matches_primary:
            positions = [CREW_SLOT_POSITION_PRIMARY]
            if role.code in SECONDARY_SEATS:
                positions.append(CREW_SLOT_POSITION_SECONDARY)
        elif role.code == 'excavator_operator' and is_excavator_assistant_specialization(spec):
            positions = [CREW_SLOT_POSITION_SECONDARY]
        else:
            continue
        result.append({'id': spec.pk, 'name': spec.name, 'positions': positions})
    return result


def _save_crew_specialization(employee, role, position, specialization_id, actor):
    from users.oup_services import employee_work_category_blockers

    choices_by_position = active_specializations_for_positions({employee.personnel_position_id})
    offered = crew_specialization_choices(employee, role, choices_by_position)
    if not any(item['id'] == specialization_id and position in item['positions'] for item in offered):
        raise ValidationError('Выбор специализации изменился. Обновите данные.', code='specialization_choice_changed')
    if TemporaryWorkTransfer.objects.filter(
        employee=employee,
        status__in=[TemporaryWorkTransfer.Status.REQUESTED, TemporaryWorkTransfer.Status.APPROVED],
        effective_to__gte=timezone.localdate(),
    ).exists():
        raise ValidationError('У сотрудника уже есть временный перевод или запрос на перевод.')
    blockers = employee_work_category_blockers(employee)
    if blockers:
        raise ValidationError('Нельзя сохранить специализацию: ' + ', '.join(blockers) + '.')

    specialization = next(spec for spec in choices_by_position[employee.personnel_position_id] if spec.pk == specialization_id)
    _record_crew_specialization(employee, specialization, actor)


def _record_crew_specialization(employee, specialization, actor):
    from users.oup_services import emit_employee_changed

    employee.base_specialization = specialization
    employee.work_category = legacy_work_category_for_specialization(specialization)
    employee.save(update_fields=['base_specialization', 'work_category', 'updated_at'])
    AdminActionLog.objects.create(
        actor=actor,
        action='Заместитель начальника: сохранена специализация при назначении',
        action_code='deputy_crew_specialization_saved',
        object_type='Employee',
        object_id=str(employee.pk),
        object_repr=employee.full_name,
        old_value='Специализация не указана',
        new_value=specialization.name,
    )
    emit_employee_changed(employee, 'crew_specialization_saved')


def _validate_crew_position(role, position):
    if position not in CREW_SLOT_POSITIONS:
        raise ValidationError('Неизвестная позиция в экипаже.', code='invalid_crew_position')
    if position == CREW_SLOT_POSITION_SECONDARY and role.code not in SECONDARY_SEATS:
        raise ValidationError('На этой технике только одно место.', code='invalid_crew_position')


def _same_retyped_tractor(assignment, role, equipment_id):
    """The target machine has already been checked against the live directory."""
    return (role.code == 'crew_tractor' and assignment.equipment_id == equipment_id
            and assignment.role.code == 'driver')


def _validate_crew_employee(employee, role, *, position=CREW_SLOT_POSITION_PRIMARY, check_live_booking=True,
                            equipment_id=None, releasing=None):
    if not employee.is_active or employee.status != Employee.Status.ACTIVE:
        raise ValidationError('Сотрудник неактивен.', code='inactive_employee')
    _validate_crew_position(role, position)
    matches_position = (
        employee_matches_work_role(employee, role, infer_from_position=True)
        if position == CREW_SLOT_POSITION_PRIMARY
        else secondary_employee_matches_work_role(employee, role)
    )
    if not matches_position:
        position_label = (
            'основной рабочей роли'
            if position == CREW_SLOT_POSITION_PRIMARY
            else ('помощника машиниста' if role.code == 'excavator_operator' else 'стажёра')
        )
        raise ValidationError(
            f'Производственная специализация сотрудника не соответствует позиции {position_label}.',
            code='invalid_work_category',
        )
    if not check_live_booking:
        return
    other_assignment = (
        EquipmentAssignment.objects
        .filter(
            employee=employee,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
            shift__isnull=True,
            role__isnull=False,
            shift_type__in=WorkShiftType.values,
        )
        .exclude(role=role)
        .exclude(pk=getattr(releasing, 'pk', None))
        .select_related('equipment__equipment_type')
        .first()
    )
    # The directory may have moved this very machine from trucks to tractors.
    # Only the same primary driver may re-confirm it under the new category.
    if (other_assignment and position == CREW_SLOT_POSITION_PRIMARY
            and _same_retyped_tractor(other_assignment, role, equipment_id)):
        return
    if other_assignment:
        raise ValidationError(
            f'{employee.full_name} уже назначен: {other_assignment.equipment.equipment_type.name} '
            f'{other_assignment.equipment.garage_number}, {other_assignment.get_shift_type_display().lower()}.',
            code='assignment_conflict',
        )


def validate_employee_equipment_organization(employee, equipment):
    """Подрядчик может работать только на технике своей организации."""
    if employee.employment_type != Employee.EmploymentType.CONTRACTOR:
        return
    if not employee.contractor_access_is_valid():
        raise ValidationError(
            'Допуск сотрудника подрядчика не действует.',
            code='contractor_access_expired',
        )
    if not equipment.contractor_organization_id:
        raise ValidationError(
            'Сотрудника подрядчика можно назначить только на подрядную технику его организации.',
            code='contractor_equipment_required',
        )
    if equipment.contractor_organization_id != employee.contractor_organization_id:
        raise ValidationError(
            'Организация сотрудника не совпадает с владельцем техники.',
            code='contractor_organization_mismatch',
        )


def crew_bookings_on_other_equipment(plan, employee_ids=None, *, equipment_id=None, releasing=None):
    """Other categories that reserve a worker on this production date, in any crew position."""
    bookings = {}
    if plan.housing_preparation_id:
        scope = {'plan__housing_preparation_id': plan.housing_preparation_id}
    else:
        scope = {'plan__work_date': plan.work_date, 'plan__status__in': (CrewPlanStatus.DRAFT, CrewPlanStatus.PUBLISHED)}
    slots = CrewPlanSlot.objects.filter(**scope).exclude(plan__role_id=plan.role_id)
    assignments = EquipmentAssignment.objects.within_watch().filter(
        status=AssignmentStatus.ACCEPTED, ended_at__isnull=True, shift__isnull=True,
        role__isnull=False, shift_type__in=WorkShiftType.values,
    ).exclude(role_id=plan.role_id)
    if plan.role.code == 'crew_tractor':
        # Published truck snapshots are immutable. They must not reserve a seat
        # that no longer exists on the truck board. Never compare garage numbers.
        tractors = equipment_queryset_for_work_role(plan.role.code).order_by().values('pk')
        if equipment_id is not None:
            tractors = tractors.filter(pk=equipment_id)
        slots = slots.exclude(plan__role__code='driver', equipment_id__in=tractors)
        assignments = assignments.exclude(role__code='driver', equipment_id__in=tractors)
        if releasing is not None:
            assignments = assignments.exclude(pk=releasing.pk)
            slots = slots.exclude(
                plan__role__code='driver', plan__status=CrewPlanStatus.PUBLISHED,
                equipment_id=releasing.equipment_id, shift_type=releasing.shift_type,
                employee_id=releasing.employee_id,
            )
    if employee_ids is not None:
        employee_ids = set(employee_ids)
        if not employee_ids:
            return bookings
        slots = slots.filter(Q(employee_id__in=employee_ids) | Q(secondary_employee_id__in=employee_ids)
                             | Q(reported_employee_id__in=employee_ids))
        assignments = assignments.filter(employee_id__in=employee_ids)

    def remember(employee_id, equipment_type, number, shift, status):
        if employee_id and (employee_ids is None or employee_id in employee_ids):
            bookings.setdefault(employee_id, f'{equipment_type} {number}, {WorkShiftType(shift).label.lower()} ({status})')

    for kind, number, shift, status, primary, secondary, reported in slots.order_by('pk').values_list(
        'equipment__equipment_type__name', 'equipment__garage_number', 'shift_type', 'plan__status',
        'employee_id', 'secondary_employee_id', 'reported_employee_id',
    ):
        for employee_id in (primary, secondary, reported):
            remember(employee_id, kind, number, shift, CrewPlanStatus(status).label.lower())
    if not plan.housing_preparation_id and plan.work_date == production_work_date():
        for employee_id, kind, number, shift in assignments.order_by('pk').values_list(
            'employee_id', 'equipment__equipment_type__name', 'equipment__garage_number', 'shift_type',
        ):
            remember(employee_id, kind, number, shift, 'действующее назначение')
    return bookings


def validate_other_crew_bookings(plan, employee_ids, *, equipment_id=None, releasing=None):
    bookings = crew_bookings_on_other_equipment(plan, employee_ids, equipment_id=equipment_id, releasing=releasing)
    if bookings:
        employee_id, location = next(iter(bookings.items()))
        name = Employee.objects.values_list('full_name', flat=True).get(pk=employee_id)
        raise ValidationError(f'{name} уже в экипаже: {location}. Сначала освободите прежнее место.',
                              code='duplicate_employee')


def _validate_crew_equipment(equipment, role):
    if not equipment_queryset_for_work_role(role.code).filter(pk=equipment.pk).exists():
        raise ValidationError(
            'Техника неактивна или не соответствует выбранной рабочей роли.',
            code='invalid_equipment',
        )


def _expired_watch_seats(plan, slots):
    """Refresh copied seats at shift end without touching an operator's draft edits."""
    now = timezone.now()
    if plan.work_date != production_work_date(now):
        return []
    day_start, _ = production_day_bounds(plan.work_date)
    assignments = EquipmentAssignment.objects.filter(
        role=plan.role, status=AssignmentStatus.ACCEPTED, shift__isnull=True,
    )
    expired = set(assignments.filter(planned_ends_at__range=(day_start, now)).values_list(
        'equipment_id', 'shift_type', 'employee_id',
    ))
    if not expired:
        return []
    active = set(assignments.within_watch(now).filter(ended_at__isnull=True).values_list('equipment_id', 'shift_type'))
    changed = []
    for slot in slots:
        key = (slot.equipment_id, slot.shift_type)
        if key in active or (*key, slot.baseline_employee_id) not in expired:
            continue
        if slot.employee_id == slot.baseline_employee_id:
            slot.employee_id = None
        slot.baseline_employee_id = None
        changed.append(slot)
    return changed


def _refresh_expired_watch_seats(plan):
    changed = _expired_watch_seats(plan, plan.slots.filter(baseline_employee_id__isnull=False))
    CrewPlanSlot.objects.bulk_update(changed, ['employee', 'baseline_employee'])
    return len(changed)


def _sync_crew_draft_equipment_slots(plan, *, actor=None, bump_version=True):
    """Reconcile an editable crew draft with the active equipment directory.

    Active equipment may legitimately arrive or leave during a watch. New
    equipment receives day/night slots. Equipment disabled in the directory is
    removed from the draft together with its slots, so its crew members return
    to the unassigned pool instead of blocking publication.
    """
    prepared = plan.housing_preparation_id is not None
    refreshed_count = 0 if prepared else _refresh_expired_watch_seats(plan)
    equipment = list(equipment_queryset_for_work_role(plan.role.code))
    active_equipment_ids = {item.id for item in equipment}
    obsolete_slots = plan.slots.exclude(equipment_id__in=active_equipment_ids)
    removed_slot_count = obsolete_slots.count()
    if removed_slot_count:
        obsolete_slots.delete()

    existing_slots = set(
        plan.slots.values_list('equipment_id', 'shift_type')
    )
    missing_equipment_ids = {
        item.id
        for item in equipment
        if any(
            (item.id, shift_type) not in existing_slots
            for shift_type in WorkShiftType.values
        )
    }
    if not missing_equipment_ids and not removed_slot_count and not refreshed_count:
        return 0

    used_employee_ids = {
        person for row in plan.slots.values_list('employee_id', 'secondary_employee_id', 'reported_employee_id')
        for person in row if person
    }
    slots = _missing_crew_slots(plan, equipment, missing_equipment_ids, existing_slots, used_employee_ids)
    CrewPlanSlot.objects.bulk_create(slots)
    if (slots or removed_slot_count or refreshed_count) and bump_version:
        plan.version += 1
        update_fields = ['version', 'updated_at']
        if actor is not None:
            plan.updated_by = actor
            update_fields.append('updated_by')
        plan.save(update_fields=update_fields)
    return len(slots) + removed_slot_count + refreshed_count


def _previous_daily_crew(plan, *, include_draft=False):
    """Only inherit from the current watch, never through an intervening empty plan."""
    if (plan.housing_preparation_id or plan.status != CrewPlanStatus.DRAFT
            or plan.work_date != production_work_date()):
        return None
    from .crew_watch_swap import SWAP_ACTION

    statuses = [CrewPlanStatus.PUBLISHED]
    if include_draft:
        statuses.append(CrewPlanStatus.DRAFT)
    last = CrewPlan.objects.filter(
        role_id=plan.role_id, status__in=statuses,
        housing_preparation__isnull=True, work_date__lt=plan.work_date,
    ).order_by('-work_date', '-revision').first()
    if not last:
        return None
    since = last.created_at if last.status == CrewPlanStatus.DRAFT else last.published_at
    # All categories published by the handover share its exact timestamp.
    # Only a later handover separates that publication from the next day.
    if not since or AdminActionLog.objects.filter(action_code=SWAP_ACTION, created_at__gt=since).exists():
        return None
    return last


def _carried_reported_seats(plan, primary, secondary, used, *, include_draft):
    """Keep factual seats visible in the new draft without granting operational assignments."""
    last = _previous_daily_crew(plan, include_draft=include_draft)
    if not last:
        return {}
    factual = Q(reported_employee__isnull=False)
    if last.status == CrewPlanStatus.DRAFT:
        # A previously reported worker can be confirmed in the draft before publication.
        # Preserve only that same person on that same seat, never an unrelated draft edit.
        factual |= Q(employee_id=F('baseline_reported_employee_id'))
    candidates = {}
    for seat in last.slots.filter(factual).select_related(
        'equipment', 'reported_employee__contractor_organization', 'employee__contractor_organization',
    ):
        key = (seat.equipment_id, seat.shift_type)
        person = seat.reported_employee or seat.employee
        if key in primary or not person.is_active or person.status != Employee.Status.ACTIVE:
            continue
        try:
            validate_employee_equipment_organization(person, seat.equipment)
        except ValidationError:
            continue
        candidates[key] = person.pk
    if not candidates:
        return {}
    busy = used | set(primary.values()) | set(secondary.values())
    busy.update(crew_bookings_on_other_equipment(plan, candidates.values()))
    busy.update(blocked_off_equipment_ids(plan.work_date))
    return {key: person for key, person in candidates.items() if person not in busy}


def _carried_secondary_seats(plan, primary_by_slot):
    """First daily draft only. A newer publication, even an empty one, replaces the old crew."""
    last = _previous_daily_crew(plan)
    if not last:
        return {}
    # A reported operator has no live assignment. Keep the second seat without granting
    # the operator an assignment. A replacement primary or an expired primary breaks the pair.
    candidates = {
        (machine, shift): second
        for machine, shift, primary, second in last.slots.filter(
            secondary_employee__is_active=True, secondary_employee__status=Employee.Status.ACTIVE,
        ).values_list('equipment_id', 'shift_type', 'employee_id', 'secondary_employee_id')
        if primary_by_slot.get((machine, shift)) == primary
    }
    busy = set(primary_by_slot.values())
    busy.update(crew_bookings_on_other_equipment(plan, candidates.values()))
    return {key: person for key, person in candidates.items() if person not in busy}


def _missing_crew_slots(plan, equipment, missing_equipment_ids, existing_slots, used_employee_ids,
                        *, include_draft_facts=True):
    # Both the board and its read-only export inherit the same people on first open.
    prepared = plan.housing_preparation_id is not None
    active_assignments = (
        EquipmentAssignment.objects.within_watch()
        .filter(
            role=plan.role,
            equipment_id__in=missing_equipment_ids,
            shift_type__in=WorkShiftType.values,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
            shift__isnull=True,
        )
        .order_by('-assigned_at', '-id')
    )
    baseline_by_slot = {}
    for assignment in active_assignments if not prepared and plan.work_date <= production_work_date() else ():
        baseline_by_slot.setdefault(
            (assignment.equipment_id, assignment.shift_type),
            assignment.employee_id,
        )

    published_plan = None if prepared else (
        CrewPlan.objects.filter(
            work_date=plan.work_date,
            role=plan.role,
            status=CrewPlanStatus.PUBLISHED,
        )
        .exclude(pk=plan.pk)
        .order_by('-revision')
        .first()
    )
    if published_plan:
        baseline_secondary_by_slot = {
            (equipment_id, shift_type): employee_id
            for equipment_id, shift_type, employee_id in published_plan.slots.values_list(
                'equipment_id',
                'shift_type',
                'secondary_employee_id',
            )
        }
        reported_by_slot = {
            (equipment_id, shift): employee_id
            for equipment_id, shift, employee_id in published_plan.slots.filter(
                reported_employee__isnull=False,
            ).values_list('equipment_id', 'shift_type', 'reported_employee_id')
        }
    else:
        baseline_secondary_by_slot = _carried_secondary_seats(plan, baseline_by_slot)
        reported_by_slot = _carried_reported_seats(
            plan, baseline_by_slot, baseline_secondary_by_slot, used_employee_ids, include_draft=include_draft_facts,
        )
    slots = []
    for item in equipment:
        if item.id not in missing_equipment_ids:
            continue
        for shift_type in WorkShiftType.values:
            slot_key = (item.id, shift_type)
            if slot_key in existing_slots:
                continue
            employee_id = baseline_by_slot.get(slot_key)
            if employee_id in used_employee_ids:
                employee_id = None
            if employee_id:
                used_employee_ids.add(employee_id)
            secondary_employee_id = baseline_secondary_by_slot.get(slot_key)
            if secondary_employee_id in used_employee_ids:
                secondary_employee_id = None
            if secondary_employee_id:
                used_employee_ids.add(secondary_employee_id)
            reported_id = None if employee_id else reported_by_slot.get(slot_key)
            if reported_id in used_employee_ids:
                reported_id = None
            if reported_id:
                used_employee_ids.add(reported_id)
            slots.append(CrewPlanSlot(
                plan=plan,
                equipment=item,
                shift_type=shift_type,
                employee_id=employee_id,
                secondary_employee_id=secondary_employee_id,
                reported_employee_id=reported_id,
                baseline_reported_employee_id=reported_id,
                baseline_employee_id=employee_id,
                baseline_secondary_employee_id=secondary_employee_id,
            ))

    return slots


def crew_export_slots(plan, slots, *, include_draft_facts=True):
    """Project the editable board without opening drafts or persisting slot changes."""
    if plan.status not in (CrewPlanStatus.DRAFT, CrewPlanStatus.PREPARATION) or plan.preparation_transferred_at:
        return slots
    if plan.status == CrewPlanStatus.DRAFT and plan.work_date < production_work_date():
        return slots
    equipment = list(equipment_queryset_for_work_role(plan.role.code))
    active = {item.pk for item in equipment}
    slots = [slot for slot in slots if slot.equipment_id in active]
    if not plan.housing_preparation_id:
        _expired_watch_seats(plan, slots)
    existing = {(slot.equipment_id, slot.shift_type) for slot in slots}
    missing = {pk for pk in active if any((pk, shift) not in existing for shift in WorkShiftType.values)}
    if missing:
        used = {pk for slot in slots for pk in (slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id)
                if pk}
        added = _missing_crew_slots(
            plan, equipment, missing, existing, used, include_draft_facts=include_draft_facts,
        )
        person_fields = ('employee', 'secondary_employee', 'reported_employee')
        people = Employee.objects.select_related(
            'personnel_position', 'contractor_organization', 'base_specialization', 'work_schedule',
        ).in_bulk({pk for slot in added for field in person_fields if (pk := getattr(slot, field + '_id'))})
        for slot in added:
            for field in person_fields:
                if pk := getattr(slot, field + '_id'):
                    setattr(slot, field, people[pk])
        slots.extend(added)
    return slots


@transaction.atomic
def get_or_create_crew_draft(*, role, work_date=None, actor=None):
    role = _crew_plan_role(role)
    work_date = work_date or production_work_date()
    existing = (
        CrewPlan.objects.select_for_update()
        .filter(work_date=work_date, role=role, status=CrewPlanStatus.DRAFT)
        .order_by('-revision')
        .first()
    )
    if existing:
        _sync_crew_draft_equipment_slots(existing, actor=actor)
        return existing, False

    latest_revision = (
        CrewPlan.objects.filter(work_date=work_date, role=role, housing_preparation__isnull=True)
        .aggregate(value=Max('revision'))['value']
        or 0
    )
    try:
        with transaction.atomic():
            plan = CrewPlan.objects.create(
                work_date=work_date,
                role=role,
                revision=latest_revision + 1,
                created_by=actor,
                updated_by=actor,
            )
    except IntegrityError:
        concurrent_draft = (
            CrewPlan.objects.select_for_update()
            .filter(work_date=work_date, role=role, status=CrewPlanStatus.DRAFT)
            .order_by('-revision')
            .first()
        )
        if concurrent_draft:
            _sync_crew_draft_equipment_slots(concurrent_draft, actor=actor)
            return concurrent_draft, False
        raise
    _sync_crew_draft_equipment_slots(plan, actor=actor, bump_version=False)
    return plan, True


@transaction.atomic
def update_crew_draft_slot(
    *,
    plan,
    equipment,
    shift_type,
    employee,
    expected_version,
    actor=None,
    position=CREW_SLOT_POSITION_PRIMARY,
    allow_factual=False,
    validate_new_employee=None,
    reported_source=None,
    specialization_id=None,
    watch_edit_until=None,
    allow_preparation=False,
    reserve_replacement=None,
    truck_move=None,
):
    if specialization_id is not None and (not employee or reported_source is not None):
        raise ValidationError('Выберите сотрудника для сохранения специализации.')
    locked_plan = _crew_plan_instance(plan, for_update=True)
    role = _crew_plan_role(locked_plan.role)
    prepared = locked_plan.status == CrewPlanStatus.PREPARATION
    if prepared and locked_plan.preparation_transferred_at:
        raise ValidationError('Эта подготовительная расстановка уже перенесена в текущий черновик.')
    if locked_plan.status != CrewPlanStatus.DRAFT and not (prepared and allow_preparation):
        raise ValidationError('Опубликованный план нельзя редактировать.', code='plan_not_draft')
    if not prepared and (not watch_edit_until or production_work_date() > watch_edit_until):
        _validate_current_crew_plan(locked_plan, allow_future=True)
    if (prepared or locked_plan.work_date > production_work_date()) and (
        allow_factual or reported_source is not None or specialization_id is not None
    ):
        raise ValidationError('До начала производственных суток можно редактировать только плановые назначения.')
    if locked_plan.version != expected_version:
        raise ValidationError(
            'Черновик уже изменен в другом окне. Обновите данные.',
            code='stale_version',
        )
    if shift_type not in WorkShiftType.values:
        raise ValidationError('Выберите смену 1 или смену 2.', code='invalid_shift')
    position = str(position or CREW_SLOT_POSITION_PRIMARY)
    _validate_crew_position(role, position)
    employee_field = (
        'employee'
        if position == CREW_SLOT_POSITION_PRIMARY
        else 'secondary_employee'
    )

    equipment = _crew_plan_equipment(equipment)
    _validate_crew_equipment(equipment, role)
    try:
        target_slot = (
            CrewPlanSlot.objects.select_for_update(of=('self',))
            .select_related('employee', 'secondary_employee')
            .get(plan=locked_plan, equipment=equipment, shift_type=shift_type)
        )
    except CrewPlanSlot.DoesNotExist as error:
        raise ValidationError('Слот техники не найден в черновике.', code='slot_not_found') from error

    employee = _crew_plan_employee(employee)
    if truck_move is not None and (
        not employee or role.code != 'crew_tractor' or position != CREW_SLOT_POSITION_PRIMARY
        or allow_factual or reported_source is not None or specialization_id is not None
        or reserve_replacement is not None or prepared
    ):
        raise ValidationError('Пересадка доступна только на место водителя тягача.')
    if role.code == 'crew_tractor' and position == CREW_SLOT_POSITION_PRIMARY and target_slot.employee_id:
        from .tractor_transfer import pending_moves, restore_removed_driver

        pending = pending_moves(locked_plan).get(target_slot.employee_id)
        if pending:
            if employee:
                raise ValidationError('Сначала отмените пересадку, сняв водителя с тягача.')
            restore_removed_driver(pending[1], actor)
    if reserve_replacement is not None:
        from .reserve import validate_replacement
        validate_replacement(
            locked_plan, target_slot, employee, reserve_replacement, position=position,
            manual_override=allow_factual or reported_source is not None or specialization_id is not None,
        )
    if employee:
        employee = (
            Employee.objects.select_for_update(of=('self',))
            .select_related('contractor_organization')
            .get(pk=employee.pk)
        )
        validate_off_equipment_assignment(max(locked_plan.work_date, production_work_date()) if prepared
                                         else locked_plan.work_date, [employee.pk])
        if validate_new_employee is not None and (
            prepared or specialization_id is not None or not locked_plan.slots.filter(
                Q(employee=employee) | Q(secondary_employee=employee) | Q(reported_employee=employee),
            ).exists()
        ):
            validate_new_employee(employee, locked_plan.work_date)
        if specialization_id is not None:
            _save_crew_specialization(employee, role, position, specialization_id, actor)
        record_fact = reported_source is not None
        releasing = None
        if truck_move is not None:
            from .tractor_transfer import stage_move
            releasing = stage_move(locked_plan, target_slot, employee, truck_move, actor)
        try:
            _validate_crew_employee(employee, role, position=position, check_live_booking=not prepared,
                                    equipment_id=equipment.pk, releasing=releasing)
        except ValidationError as error:
            if specialization_id is not None or not (
                (allow_factual or record_fact) and position == CREW_SLOT_POSITION_PRIMARY
                and error.code == 'invalid_work_category'
            ):
                raise
            record_fact = True
        validate_employee_equipment_organization(employee, equipment)
        validate_other_crew_bookings(locked_plan, [employee.pk], equipment_id=equipment.pk, releasing=releasing)
        other_reports = locked_plan.slots.filter(reported_employee=employee)
        if reported_source is not None:
            reports = list(other_reports[:2])
            if (position != CREW_SLOT_POSITION_PRIMARY or len(reports) != 1
                    or (reports[0].equipment_id, reports[0].shift_type) != reported_source):
                raise ValidationError('Исходное место фактического состава изменилось.', code='stale_version')
            source_report = reports[0]
            if source_report.pk == target_slot.pk:
                return locked_plan
            if target_slot.employee_id or target_slot.reported_employee_id:
                raise ValidationError('Перенесите сотрудника с пометкой на свободное основное место.',
                                      code='reported_target_occupied')
            other_reports = other_reports.exclude(pk=source_report.pk)
        if position == CREW_SLOT_POSITION_PRIMARY:
            other_reports = other_reports.exclude(pk=target_slot.pk)
        if other_reports.exists():
            raise ValidationError('Сотрудник уже указан в фактическом составе.', code='duplicate_employee')
        if record_fact:
            occupied = locked_plan.slots.filter(
                Q(employee=employee) | Q(secondary_employee=employee),
            ).exclude(pk=target_slot.pk)
            if target_slot.secondary_employee_id == employee.pk or occupied.exists():
                raise ValidationError('Сотрудник уже назначен в экипаж.', code='duplicate_employee')
            if target_slot.reported_employee_id == employee.pk:
                return locked_plan
            if reported_source is not None:
                source_report.reported_employee = None
                source_report.save(update_fields=['reported_employee'])
            target_slot.employee = None
            target_slot.reported_employee = employee
            target_slot.save(update_fields=['employee', 'reported_employee'])
            locked_plan.version += 1
            locked_plan.updated_by = actor
            locked_plan.save(update_fields=['version', 'updated_by', 'updated_at'])
            return locked_plan
    replacing_report = position == CREW_SLOT_POSITION_PRIMARY and target_slot.reported_employee_id
    if replacing_report:
        target_slot.reported_employee = None
        target_slot.save(update_fields=['reported_employee'])
    if not replacing_report and getattr(target_slot, f'{employee_field}_id') == getattr(employee, 'id', None):
        return locked_plan

    source_slot = None
    source_position = None
    if employee:
        source_slots = list(
            CrewPlanSlot.objects.select_for_update(of=('self',))
            .select_related('employee', 'secondary_employee')
            .filter(
                Q(employee=employee) | Q(secondary_employee=employee),
                plan=locked_plan,
            )
            .order_by('pk')
        )
        if len(source_slots) > 1 or (source_slots and source_slots[0].employee_id == source_slots[0].secondary_employee_id):
            raise ValidationError('Сотрудник уже занимает два места. Сначала освободите лишнее место.',
                                  code='duplicate_employee')
        if source_slots:
            source_slot = source_slots[0]
            source_position = (
                CREW_SLOT_POSITION_PRIMARY
                if source_slot.employee_id == employee.id
                else CREW_SLOT_POSITION_SECONDARY
            )

    if source_slot:
        source_field = (
            'employee'
            if source_position == CREW_SLOT_POSITION_PRIMARY
            else 'secondary_employee'
        )
        displaced_employee = getattr(target_slot, employee_field)
        if displaced_employee:
            if prepared and validate_new_employee is not None:
                validate_new_employee(displaced_employee, locked_plan.work_date)
            validate_other_crew_bookings(locked_plan, [displaced_employee.pk], equipment_id=source_slot.equipment_id)
            _validate_crew_employee(
                displaced_employee,
                role,
                position=source_position,
                check_live_booking=not prepared,
                equipment_id=source_slot.equipment_id,
            )
            validate_employee_equipment_organization(
                displaced_employee,
                source_slot.equipment,
            )
        # Clear the exact source and target columns first so swaps remain portable
        # across SQLite and PostgreSQL unique constraints.
        CrewPlanSlot.objects.filter(pk=source_slot.pk).update(**{source_field: None})
        CrewPlanSlot.objects.filter(pk=target_slot.pk).update(**{employee_field: None})
        setattr(source_slot, source_field, displaced_employee)
        setattr(target_slot, employee_field, employee)
        if source_slot.pk == target_slot.pk:
            setattr(source_slot, employee_field, employee)
            source_slot.save(update_fields=list({source_field, employee_field}))
        else:
            source_slot.save(update_fields=[source_field])
            target_slot.save(update_fields=[employee_field])
    else:
        setattr(target_slot, employee_field, employee)
        target_slot.save(update_fields=[employee_field])

    locked_plan.version += 1
    locked_plan.updated_by = actor
    locked_plan.save(update_fields=['version', 'updated_by', 'updated_at'])
    return locked_plan


def _close_expired_watch_assignments(queryset, moment):
    queryset.filter(ended_at__isnull=True, planned_ends_at__lte=moment).update(ended_at=F('planned_ends_at'))


def _merge_watch_crew_slots(slots, current_assignments, watch_scope):
    """Retain other brigades' live seats when publishing a transferred draft."""
    period, members, transferred = watch_scope
    managed = transferred | {slot.employee_id for slot in slots if slot.employee_id in members}
    scoped_assignments = {
        (item.equipment_id, item.shift_type): item for item in current_assignments
    }
    inherited = set()
    for slot in slots:
        current = scoped_assignments.get((slot.equipment_id, slot.shift_type))
        current_id = current.employee_id if current else None
        if slot.baseline_employee_id is not None and slot.baseline_employee_id != current_id:
            raise ValidationError('Базовая расстановка изменилась. Сверьте черновик с рабочими назначениями.', code='stale_baseline')
        if current and current.employee_id not in managed:
            if slot.employee_id not in (None, current_id) or (
                slot.baseline_employee_id == current_id and slot.employee_id is None
            ):
                raise ValidationError(f'{slot.equipment}: место занято действующим назначением вне этой бригады.')
            slot.employee = current.employee
            inherited.add(slot.pk)
        elif slot.employee_id and slot.employee_id not in managed:
            raise ValidationError(f'{slot.employee.full_name}: сотрудник вне списка заезда этой бригады.')
        elif current and current.watch_period_id and current.watch_period_id != period.pk:
            raise ValidationError(f'{current.employee.full_name}: действует назначение другой вахты.')
        slot.baseline_employee_id = current_id
    CrewPlanSlot.objects.bulk_update(slots, ['employee', 'baseline_employee'])
    return inherited


def _crew_watch_terms(slot, *, watch_scope, current_assignments, work_date, moment, inherited=False,
                      reconfirm_dates=False, previous_assignment=None):
    from settlement.watch_arrival_transfer import personal_watch_end

    if inherited or not slot.employee_id:
        return None, None
    prior = next((item for item in current_assignments if item.employee_id == slot.employee_id and item.watch_period_id), None)
    if previous_assignment and previous_assignment.watch_period_id:
        prior = previous_assignment
    destination = next((item for item in current_assignments if item.watch_period_id and
                        (item.equipment_id, item.shift_type) == (slot.equipment_id, slot.shift_type)), None)
    existing = next((item for item in current_assignments if
                     (item.equipment_id, item.shift_type, item.employee_id) ==
                     (slot.equipment_id, slot.shift_type, slot.employee_id)), None)
    if existing and not watch_scope and not existing.watch_period_id:
        return None, None
    if watch_scope:
        period = watch_scope[0]
    elif prior:
        period = prior.watch_period
    elif destination:
        period = destination.watch_period
    else:
        periods = {item.watch_period_id: item.watch_period for item in current_assignments if item.watch_period_id}
        terms = []
        for candidate in periods.values():
            last = personal_watch_end(period=candidate, employee=slot.employee, work_date=work_date, missing_ok=True)
            if last:
                terms.append((candidate, last))
        if not terms:
            return None, None
        if len(terms) > 1:
            raise ValidationError(f'{slot.employee.full_name}: найдены несколько действующих списков заезда.')
        period, last = terms[0]
        return period.pk, _checked_watch_end(slot, last, moment)
    if ((destination and destination.watch_period_id != period.pk)
            or (prior and prior.watch_period_id != period.pk)):
        raise ValidationError(f'{slot.employee.full_name}: конфликт с действующей расстановкой другой вахты.')
    if prior and not watch_scope and not reconfirm_dates:
        # Preserve the approved last production date when moving the worker.
        last = production_work_date(prior.planned_ends_at - timedelta(microseconds=1))
    else:
        last = personal_watch_end(period=period, employee=slot.employee, work_date=work_date)
    return period.pk, _checked_watch_end(slot, last, moment)


def _checked_watch_end(slot, last, moment):
    end = production_shift_bounds(last, slot.shift_type)[1]
    if end <= moment:
        raise ValidationError(f'{slot.employee.full_name}: срок работы на вахте завершён.')
    return end


def _unique_crew_profiles(people):
    """A temporary transfer or open shift must never become a permanent profile edit."""
    missing = {p.pk: p.personnel_position_id for p in people if p.personnel_position_id and not p.base_specialization_id}
    if not missing:
        return {}
    choices = active_specializations_for_positions(set(missing.values()))
    frozen = set(TemporaryWorkTransfer.objects.filter(
        employee_id__in=missing, effective_to__gte=timezone.localdate(),
        status__in=[TemporaryWorkTransfer.Status.REQUESTED, TemporaryWorkTransfer.Status.APPROVED],
    ).values_list('employee_id', flat=True))
    frozen.update(EmployeeShift.objects.filter(
        employee_id__in=missing, closed_at__isnull=True,
    ).values_list('employee_id', flat=True))
    return {
        pk: choices[position][0] for pk, position in missing.items()
        if pk not in frozen and len(choices.get(position, ())) == 1
    }


def _prepare_crew_access(plan, role, actor, *, inherited=()):
    """Only verified live seats. Publication already holds the employees' row locks."""
    if not role.is_active:
        return
    app = Role.objects.filter(code='driver', is_active=True).first() if role.code == 'crew_tractor' else role
    if not app or app.code not in PRODUCTION_APP_ROLE_CODES:
        return
    slots = _published_primary_seats(role.code).filter(plan=plan).exclude(pk__in=inherited)
    seats = {}
    for pk, primary, partner in slots.values_list('pk', 'employee_id', 'secondary_employee_id'):
        seats[primary] = (pk, False)
        if partner:
            seats[partner] = (pk, True)

    # Never bypass a denial by adding a second field login. Keep all existing PINs.
    accesses = EmployeeAccess.objects.filter(employee_id__in=seats, role__code__in=PRODUCTION_APP_ROLE_CODES)
    denied = accesses.filter(
        Q(is_active=False) | Q(status__in=[EmployeeAccess.Status.BLOCKED, EmployeeAccess.Status.DEACTIVATED])
    )
    existing = set(accesses.filter(role=app).values_list('employee_id', flat=True))
    people = list(Employee.objects.filter(
        pk__in=seats, is_active=True, status=Employee.Status.ACTIVE, is_protected=False,
    ).exclude(pk__in=denied.values('employee_id')).exclude(
        Q(pk__in=existing) & (Q(base_specialization__isnull=False) | Q(personnel_position__isnull=True))
    ).select_related('base_specialization__access_role', 'contractor_organization').order_by('pk'))
    inferred = _unique_crew_profiles(people)
    for person in people:
        # Planning can infer a unique profile. Sign-in requires it to be saved.
        specialization = inferred.get(person.pk)
        if specialization:
            person.base_specialization = specialization
        if not app_role_matches_profile(person, app.code, allow_pending_access=True):
            continue
        if specialization:
            _record_crew_specialization(person, specialization, actor)
        if person.pk in existing:
            continue
        slot_id, partner = seats[person.pk]
        access = EmployeeAccess.objects.create(
            employee=person, role=app, access_code='',
            status=EmployeeAccess.Status.NOT_ACTIVATED, is_active=True,
        )
        AdminActionLog.objects.create(
            actor=actor, action=('Подготовлен доступ напарника при публикации расстановки' if partner
                                 else 'Подготовлен доступ основного сотрудника при публикации расстановки'),
            action_code='crew_partner_access_prepared' if partner else 'crew_primary_access_prepared',
            object_type='EmployeeAccess',
            object_id=str(access.pk), object_repr=person.full_name,
            new_value=f'{app.name} · ожидает активации', comment=f'План №{plan.pk}, место №{slot_id}',
        )


@dataclass(frozen=True)
class _CrewHandover:
    at: datetime
    by_employee: dict[int, EquipmentAssignment]


@transaction.atomic
def publish_crew_handover(plans, *, access, receipt):
    """Replace the entire watch in one transaction, including empty categories."""
    actor, access = _locked_deputy_publish_access(actor_access=access, actor=access.employee)
    plans = sorted(plans, key=lambda p: p.role_id)
    # Release the old bindings together: two people can trade categories in either
    # order. Keep the locked rows for stale-draft checks, personal terms and events.
    bindings = EquipmentAssignment.objects.filter(
        role_id__in=[p.role_id for p in plans], status=AssignmentStatus.ACCEPTED,
        ended_at__isnull=True, shift__isnull=True, shift_type__in=WorkShiftType.values,
    )
    _close_expired_watch_assignments(bindings, receipt.created_at)
    previous = {
        item.employee_id: item
        for item in bindings.select_for_update(of=('self',)).select_related('watch_period').order_by('pk')
    }
    bindings.filter(pk__in=[a.pk for a in previous.values()]).update(
        ended_at=receipt.created_at, ended_by=actor,
    )
    handover = _CrewHandover(receipt.created_at, previous)
    published = []
    try:
        for plan in plans:
            published.append(_publish_crew_plan_once(
                plan=plan, expected_version=plan.version, actor=actor, actor_access=access,
                handover=handover,
            ))
        # Until the last publication, a previous revision of another category
        # can still reserve a person who has legitimately moved to this one.
        for plan in published:
            validate_plan_crew_bookings(plan)
    except ValidationError as error:
        raise ValidationError(
            f'{CATEGORY_LABELS[plan.role.code]}. {error.messages[0]} Вахты не поменялись.',
            code=getattr(error, 'code', None),
        ) from error


@transaction.atomic
def _publish_crew_plan_once(*, plan, expected_version, actor=None, actor_access=None, watch_scope=None,
                            handover=None, truck_moves=None, isolated_release=None, effective_at=None):
    if actor_access is not None and not handover:
        actor, actor_access = _locked_deputy_publish_access(
            actor_access=actor_access,
            actor=actor,
        )
    locked_plan = _crew_plan_instance(plan, for_update=True)
    role = _crew_plan_role(locked_plan.role)
    if locked_plan.status != CrewPlanStatus.DRAFT:
        raise ValidationError('Этот план уже опубликован.', code='plan_not_draft')
    now = handover.at if handover else effective_at or timezone.now()
    work_date = production_work_date(now)
    if watch_scope is None:
        from settlement.watch_arrival_transfer import transferred_project

        if transferred_project(locked_plan):
            raise ValidationError('Для этого черновика подтвердите «Опубликовать на вахту» в «Расстановке».')
        _validate_current_crew_plan(locked_plan)
    if locked_plan.version != expected_version:
        raise ValidationError(
            'Черновик уже изменен в другом окне. Обновите данные.',
            code='stale_version',
        )

    prior_trucks = {}
    if not handover and not watch_scope:
        if role.code == 'driver' and not isolated_release:
            from .tractor_transfer import check_truck_publication
            check_truck_publication(locked_plan)
        if role.code == 'crew_tractor':
            from .tractor_transfer import publish_releases
            prior_trucks = publish_releases(locked_plan, truck_moves, actor, actor_access, now)

    slots = list(
        CrewPlanSlot.objects.select_for_update(of=('self',))
        .filter(plan=locked_plan)
        .select_related(
            'equipment',
            'equipment__equipment_type',
            'equipment__contractor_organization',
            'employee',
            'employee__contractor_organization',
            'secondary_employee',
            'secondary_employee__contractor_organization',
            'baseline_employee',
            'baseline_employee__contractor_organization',
            'baseline_secondary_employee',
            'baseline_secondary_employee__contractor_organization',
        )
        .order_by('equipment_id', 'shift_type')
    )
    active_equipment = list(equipment_queryset_for_work_role(role.code))
    active_equipment_ids = {item.id for item in active_equipment}
    expected_slot_keys = {
        (equipment_id, shift_type)
        for equipment_id in active_equipment_ids
        for shift_type in WorkShiftType.values
    }
    actual_slot_keys = {(slot.equipment_id, slot.shift_type) for slot in slots}
    if actual_slot_keys != expected_slot_keys:
        raise ValidationError(
            'Состав активной техники изменился. Создайте свежий черновик.',
            code='stale_baseline',
        )

    assignment_scope = EquipmentAssignment.objects.filter(
        Q(role=role) | Q(equipment_id__in=active_equipment_ids)
        | Q(employee_id__in=[slot.employee_id for slot in slots if slot.employee_id]),
    )
    if handover or isolated_release or prior_trucks:
        assignment_scope = assignment_scope.filter(shift__isnull=True)
    _close_expired_watch_assignments(assignment_scope, now)
    current_role_assignments = list(
        EquipmentAssignment.objects.select_for_update(of=('self',))
        .filter(
            role=role, status=AssignmentStatus.ACCEPTED, ended_at__isnull=True,
            shift__isnull=True, shift_type__in=WorkShiftType.values,
        )
        .select_related('employee', 'watch_period')
        .order_by('-assigned_at', '-id')
    )
    if handover and current_role_assignments:
        raise ValidationError('Рабочие назначения изменились. Обновите расстановку.', code='stale_baseline')
    inherited = _merge_watch_crew_slots(slots, current_role_assignments, watch_scope) if watch_scope else set()

    reported_ids = [slot.reported_employee_id for slot in slots if slot.reported_employee_id]
    if len(reported_ids) != len(set(reported_ids)):
        raise ValidationError('В фактической расстановке сотрудник указан дважды.', code='duplicate_employee')
    target_employee_ids = set()
    for slot in slots:
        _validate_crew_equipment(slot.equipment, role)
        for position, employee in (
            (CREW_SLOT_POSITION_PRIMARY, slot.employee),
            (CREW_SLOT_POSITION_SECONDARY, slot.secondary_employee),
        ):
            if not employee:
                continue
            if position != CREW_SLOT_POSITION_PRIMARY or slot.pk not in inherited:
                _validate_crew_employee(employee, role, position=position, equipment_id=slot.equipment_id)
                validate_employee_equipment_organization(employee, slot.equipment)
            if employee.id in target_employee_ids or employee.id in reported_ids:
                raise ValidationError(
                    'Сотрудник назначен более чем в одну позицию экипажа.',
                    code='duplicate_employee',
                )
            target_employee_ids.add(employee.id)

    occupied_ids = target_employee_ids.union(reported_ids)
    if occupied_ids:
        list(
            Employee.objects.select_for_update()
            .filter(id__in=occupied_ids)
            .order_by('id')
        )
        active_targets = occupied_ids - {slot.employee_id for slot in slots if slot.pk in inherited}
        validate_off_equipment_assignment(work_date, active_targets)
        refreshed_employees = (
            Employee.objects.select_related('contractor_organization')
            .in_bulk(target_employee_ids)
        )
        for slot in slots:
            if slot.employee_id and slot.pk not in inherited:
                slot.employee = refreshed_employees[slot.employee_id]
                _validate_crew_employee(
                    slot.employee,
                    role,
                    position=CREW_SLOT_POSITION_PRIMARY,
                    equipment_id=slot.equipment_id,
                )
                validate_employee_equipment_organization(slot.employee, slot.equipment)
            if slot.secondary_employee_id:
                slot.secondary_employee = refreshed_employees[slot.secondary_employee_id]
                _validate_crew_employee(
                    slot.secondary_employee,
                    role,
                    position=CREW_SLOT_POSITION_SECONDARY,
                )
                validate_employee_equipment_organization(
                    slot.secondary_employee,
                    slot.equipment,
                )

    current_published_plan = (
        CrewPlan.objects.select_for_update()
        .filter(
            work_date=locked_plan.work_date,
            role=role,
            status=CrewPlanStatus.PUBLISHED,
        )
        .exclude(pk=locked_plan.pk)
        .order_by('-revision')
        .first()
    )
    current_secondary_by_slot = {}
    if current_published_plan:
        current_secondary_by_slot = {
            (equipment_id, shift_type): employee_id
            for equipment_id, shift_type, employee_id in (
                CrewPlanSlot.objects.select_for_update(of=('self',))
                .filter(plan=current_published_plan)
                .values_list('equipment_id', 'shift_type', 'secondary_employee_id')
            )
        }
    elif not handover and any(slot.baseline_secondary_employee_id for slot in slots):
        # Check only inherited seats. Never populate a blank or manually edited draft on publish.
        primary = {(s.equipment_id, s.shift_type): s.baseline_employee_id for s in slots}
        carried = _carried_secondary_seats(locked_plan, primary)
        current_secondary_by_slot = {
            (s.equipment_id, s.shift_type): (
                carried.get((s.equipment_id, s.shift_type))
                if s.secondary_employee_id == s.baseline_secondary_employee_id else s.baseline_secondary_employee_id
            )
            for s in slots if s.baseline_secondary_employee_id
        }
    # A handover checked yesterday's inherited seats in the signed preview.
    # The receipt now blocks that inheritance. Still check a same-day publication.
    if (current_published_plan or not handover) and any(
        current_secondary_by_slot.get((slot.equipment_id, slot.shift_type))
        != slot.baseline_secondary_employee_id
        for slot in slots
    ):
        raise ValidationError(
            'Состав помощников и стажёров изменился после создания черновика. Обновите данные.',
            code='stale_baseline',
        )

    current_by_slot = {}
    baseline = ([a for a in handover.by_employee.values() if a.role_id == role.pk]
                if handover else current_role_assignments)
    for assignment in baseline:
        current_by_slot.setdefault(
            (assignment.equipment_id, assignment.shift_type),
            assignment.employee_id,
        )
    stale_slots = [
        slot
        for slot in slots
        if current_by_slot.get((slot.equipment_id, slot.shift_type)) != slot.baseline_employee_id
    ]
    if stale_slots:
        raise ValidationError(
            'Базовая расстановка изменилась после создания черновика. Обновите данные.',
            code='stale_baseline',
        )

    target_slot_keys = {
        (slot.equipment_id, slot.shift_type)
        for slot in slots
        if slot.employee_id
    }
    targets = {slot.employee_id: slot.equipment_id for slot in slots if slot.employee_id}
    primary_employee_ids = set(targets)
    other_role_assignments = (
        EquipmentAssignment.objects.select_for_update(of=('self',))
        .filter(
            employee_id__in=primary_employee_ids,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
            shift__isnull=True,
            role__isnull=False,
            shift_type__in=WorkShiftType.values,
        )
        .exclude(role=role)
        .select_related('role', 'watch_period')
    )
    # Only explicit publication may replace a primary driver's binding on the
    # same machine. Factual-only records, historical plans and shifts stay intact.
    retyped = []
    for assignment in other_role_assignments:
        if not _same_retyped_tractor(assignment, role, targets[assignment.employee_id]):
            raise ValidationError(
                'Один из сотрудников уже назначен по другой рабочей роли.',
                code='assignment_conflict',
            )
        retyped.append(assignment)

    outside_slot_assignments = list(
        EquipmentAssignment.objects.select_for_update()
        .filter(
            equipment_id__in={key[0] for key in target_slot_keys},
            shift_type__in={key[1] for key in target_slot_keys},
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
            shift__isnull=True,
            role__isnull=False,
        )
        .exclude(role=role)
        .exclude(pk__in=[item.pk for item in retyped])
    )
    outside_slot_conflict = next(
        (
            assignment
            for assignment in outside_slot_assignments
            if (assignment.equipment_id, assignment.shift_type) in target_slot_keys
        ),
        None,
    )
    if outside_slot_conflict:
        raise ValidationError(
            'Один из слотов уже занят назначением вне публикуемого плана.',
            code='assignment_conflict',
        )

    current_scope_assignments = list(
        EquipmentAssignment.objects.select_for_update()
        .filter(
            role=role,
            status__in=(AssignmentStatus.PENDING, AssignmentStatus.ACCEPTED),
            ended_at__isnull=True,
            shift__isnull=True,
            shift_type__in=WorkShiftType.values,
        )
    )
    desired_slots = {
        (slot.equipment_id, slot.shift_type, slot.employee_id): slot
        for slot in slots
        if slot.employee_id
    }
    current_semantic_triples = {
        (assignment.equipment_id, assignment.shift_type, assignment.employee_id)
        for assignment in current_scope_assignments
        if assignment.employee_id
    }
    if handover:
        current_semantic_triples.update(
            (a.equipment_id, a.shift_type, a.employee_id) for a in baseline
        )
    changed_semantic_triples = current_semantic_triples.symmetric_difference(
        desired_slots.keys()
    )
    from rotations.arrival_roster_routing import revised_watch_assignment_employee_ids

    prior_assignments = handover.by_employee.values() if handover else current_role_assignments
    reconfirmed = (
        revised_watch_assignment_employee_ids(
            assignment for assignment in prior_assignments if assignment.employee_id in primary_employee_ids
        )
        if actor_access is not None and not watch_scope and not isolated_release else set()
    )
    # Retain this driver's approved watch end without lending it to unrelated seats.
    prior_by_employee = handover.by_employee if handover else {item.employee_id: item for item in retyped}
    if prior_trucks:
        prior_by_employee.update(prior_trucks)
    watch_terms = {
        slot.pk: _crew_watch_terms(slot, watch_scope=watch_scope, current_assignments=current_role_assignments,
                                  previous_assignment=prior_by_employee.get(slot.employee_id),
                                  work_date=work_date, moment=now, inherited=slot.pk in inherited,
                                  reconfirm_dates=slot.employee_id in reconfirmed)
        for slot in desired_slots.values()
    }
    preserve_unchanged = bool(watch_scope or any(assignment.watch_period_id for assignment in current_role_assignments))
    unchanged_triples = set()
    for assignment in current_scope_assignments:
        assignment_key = (
            assignment.equipment_id,
            assignment.shift_type,
            assignment.employee_id,
        )
        source_slot = desired_slots.get(assignment_key)
        if (
            assignment.status == AssignmentStatus.ACCEPTED
            and source_slot is not None
            and assignment.employee_id not in reconfirmed
            and (
                isolated_release or source_slot.pk in inherited
                or preserve_unchanged and (
                    assignment.watch_period_id, assignment.planned_ends_at
                ) == watch_terms[source_slot.pk]
                or assignment.source_kind == EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN
                and assignment.source_crew_plan_slot_id == source_slot.pk
            )
        ):
            unchanged_triples.add(assignment_key)
    assignments_to_close = [
        assignment
        for assignment in current_scope_assignments
        if (not isolated_release or assignment.status == AssignmentStatus.ACCEPTED)
        and (not watch_scope or assignment.employee_id in
            (watch_scope[2] | {slot.employee_id for slot in slots if slot.pk not in inherited}))
        and (assignment.status == AssignmentStatus.PENDING
             or (assignment.equipment_id, assignment.shift_type, assignment.employee_id) not in unchanged_triples)
    ]

    assignments_to_close.extend(retyped)
    if isolated_release and {a.pk for a in assignments_to_close} != isolated_release:
        raise ValidationError('Состав самосвалов изменился. Обновите расстановку.', code='stale_baseline')
    for assignment in assignments_to_close:
        if assignment.status == AssignmentStatus.PENDING:
            assignment.status = AssignmentStatus.CANCELLED
        assignment.ended_at = now
        assignment.ended_by = actor
    if assignments_to_close:
        EquipmentAssignment.objects.bulk_update(
            assignments_to_close,
            ['status', 'ended_at', 'ended_by'],
        )

    new_assignments = [
        EquipmentAssignment(
            employee=slot.employee,
            role=role,
            equipment=slot.equipment,
            shift_type=slot.shift_type,
            assigned_by=actor,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=now,
            source_kind=EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN,
            source_crew_plan_slot=slot,
            watch_period_id=watch_terms[slot.pk][0],
            planned_ends_at=watch_terms[slot.pk][1],
        )
        for slot in slots
        if slot.employee_id
        and (slot.equipment_id, slot.shift_type, slot.employee_id) not in unchanged_triples
    ]
    if isolated_release and new_assignments:
        raise ValidationError('Найдены другие изменения самосвалов. Обновите расстановку.', code='stale_baseline')
    if (
        actor_access is not None
        and handover is None
        and watch_scope is None
        and preserve_unchanged
        and current_published_plan
        and not assignments_to_close
        and not new_assignments
    ):
        # Repeating a watch publication must also preserve the published plan
        # revision when every position and report is unchanged.
        published_crew = set(current_published_plan.slots.values_list(
            'equipment_id', 'shift_type', 'employee_id', 'secondary_employee_id', 'reported_employee_id',
        ))
        draft_crew = {
            (slot.equipment_id, slot.shift_type, slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id)
            for slot in slots
        }
        if published_crew == draft_crew and not off_equipment_on(
            work_date, employee_ids=active_targets if occupied_ids else set(),
        ).filter(status=OffEquipmentStatus.RESERVE).exists():
            _prepare_crew_access(current_published_plan, role, actor)
            return current_published_plan

    # Replacing a legacy/manual row with an equivalent published-plan row changes
    # provenance, not the employee's visible assignment. Keep realtime scope tied
    # to the semantic before/after difference so unchanged workers do not refresh.
    changed_employee_ids = {
        employee_id
        for _equipment_id, _shift_type, employee_id in changed_semantic_triples
        if employee_id
    }
    changed_equipment_ids = {
        equipment_id
        for equipment_id, _shift_type, _employee_id in changed_semantic_triples
        if equipment_id
    }
    changed_secondary_employee_ids = {
        employee_id
        for slot in slots
        for employee_id in (
            slot.secondary_employee_id,
            slot.baseline_secondary_employee_id,
        )
        if employee_id
        and slot.secondary_employee_id != slot.baseline_secondary_employee_id
    }
    changed_secondary_equipment_ids = {
        slot.equipment_id
        for slot in slots
        if slot.secondary_employee_id != slot.baseline_secondary_employee_id
    }
    changed_employee_ids.update(reconfirmed)
    changed_equipment_ids.update(slot.equipment_id for slot in desired_slots.values() if slot.employee_id in reconfirmed)
    changed_employee_ids.update(changed_secondary_employee_ids)
    # The primary phone must switch between autonomous and confirmed start too.
    changed_employee_ids.update(
        slot.employee_id for slot in slots
        if slot.employee_id and slot.secondary_employee_id != slot.baseline_secondary_employee_id
    )
    changed_equipment_ids.update(changed_secondary_equipment_ids)
    (
        CrewPlan.objects.select_for_update()
        .filter(
            work_date=locked_plan.work_date,
            role=role,
            status=CrewPlanStatus.PUBLISHED,
        )
        .exclude(pk=locked_plan.pk)
        .update(status=CrewPlanStatus.SUPERSEDED)
    )
    locked_plan.status = CrewPlanStatus.PUBLISHED
    locked_plan.version += 1
    locked_plan.updated_by = actor
    locked_plan.published_by = actor
    locked_plan.published_at = now
    locked_plan.save(update_fields=[
        'status',
        'version',
        'updated_by',
        'published_by',
        'published_at',
        'updated_at',
    ])
    try:
        _bulk_create_published_plan_assignments(new_assignments)
    except IntegrityError as error:
        raise ValidationError(
            'Публикация конфликтует с другим активным назначением. Обновите данные.',
            code='assignment_conflict',
        ) from error
    if actor_access is not None:
        from rotations.arrival_roster_routing import _record_published_crew_plan_routing

        published_slots = {assignment.source_crew_plan_slot_id for assignment in new_assignments}
        _record_published_crew_plan_routing(
            plan=locked_plan,
            slots=[slot for slot in slots if slot.pk in published_slots],
            actor_access=actor_access,
        )
    if not isolated_release:
        _prepare_crew_access(locked_plan, role, actor, inherited=inherited)
        clear_assigned_reserves(work_date, active_targets if occupied_ids else set(), actor, effective_at=now)
    bump_operational_state(
        'CrewPlan:published',
        event_type='personnel_assignment_changed',
        object_type='CrewPlan',
        object_id=locked_plan.id,
        payload={
            'action': 'crew_plan_published',
            'plan_id': locked_plan.id,
            'work_date': locked_plan.work_date.isoformat(),
            'role_code': role.code,
            'employee_ids': sorted(changed_employee_ids),
            'equipment_ids': sorted(changed_equipment_ids),
        },
    )
    return locked_plan


def validate_plan_crew_bookings(plan):
    people = plan.slots.values_list('employee_id', 'secondary_employee_id', 'reported_employee_id')
    validate_other_crew_bookings(plan, {pk for crew in people for pk in crew if pk})


def publish_crew_plan(*, plan, expected_version, actor=None, actor_access=None, watch_scope=None, truck_moves=None):
    """Publish once; retain a controlled OUP-role review outside a rolled-back draft."""
    try:
        with transaction.atomic():
            published = _publish_crew_plan_once(
                plan=plan, expected_version=expected_version, actor=actor, actor_access=actor_access, watch_scope=watch_scope,
                truck_moves=truck_moves,
            )
            validate_plan_crew_bookings(published)
            return published
    except ValidationError as error:
        if actor_access is not None and getattr(error, 'code', '') == 'invalid_work_category':
            from rotations.arrival_roster_routing import _record_crew_plan_role_review

            _record_crew_plan_role_review(
                plan=plan,
                actor_access=actor_access,
            )
        raise


def equipment_queryset_for_work_role(role_code):
    equipment_type_name = WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES.get(str(role_code or ''))
    if role_code in AUXILIARY_CATEGORIES:
        equipment_type_name = AUXILIARY_CATEGORIES[role_code].equipment_type
    if not equipment_type_name:
        return Equipment.objects.none()
    kind = Q(equipment_type__name__iexact=equipment_type_name)
    if role_code == 'crew_tractor':
        # SQLite's case-insensitive lookup does not fold Cyrillic directory names.
        kind |= Q(equipment_type__name__in=[equipment_type_name.lower(), equipment_type_name.upper()])
    return (
        Equipment.objects
        .filter(
            kind,
            is_active=True,
            equipment_type__is_active=True,
        )
        .select_related('equipment_type', 'model', 'contractor_organization')
        .distinct()
        .order_by('garage_number')
    )


def get_active_equipment_assignment(employee, role_code=None):
    assignments = (
        EquipmentAssignment.objects.within_watch()
        .filter(
            employee=employee,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
            shift__isnull=True,
            role__isnull=False,
            shift_type__isnull=False,
        )
        .select_related('employee', 'role', 'equipment', 'equipment__equipment_type', 'assigned_by')
        .order_by('-assigned_at', '-id')
    )
    if role_code:
        assignments = assignments.filter(role__code=role_code)
    return assignments.first()


def _published_primary_seats(role_code):
    # A new revision may replace only the second seat, retaining the primary assignment.
    latest = CrewPlan.objects.filter(
        role__code=role_code, status=CrewPlanStatus.PUBLISHED,
        work_date__lte=production_work_date(),
    ).order_by('-work_date', '-revision').values('pk')[:1]
    live = EquipmentAssignment.objects.within_watch().filter(
        employee_id=OuterRef('employee_id'), equipment_id=OuterRef('equipment_id'),
        shift_type=OuterRef('shift_type'), role__code=role_code,
        source_kind=EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN,
        source_crew_plan_slot__plan__work_date__lte=OuterRef('plan__work_date'),
        status=AssignmentStatus.ACCEPTED, ended_at__isnull=True, shift__isnull=True,
    )
    return CrewPlanSlot.objects.filter(Exists(live), plan_id__in=latest, employee_id__isnull=False)


def published_pairs(role_code):
    return _published_primary_seats(role_code).filter(
        secondary_employee__is_active=True,
        secondary_employee__status=Employee.Status.ACTIVE,
    )


def get_field_assignment(employee, role_code):
    """Project both published seats onto one assignment. Never transfer its ownership."""
    assignment = _field_assignment_for_category(employee, role_code)
    if assignment or role_code != 'driver':
        return assignment
    # Separate fleet boards share the driver app. Never grant app access here.
    tractor = _field_assignment_for_category(employee, 'crew_tractor')
    if (tractor and tractor.source_kind == EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN
            and tractor.source_crew_plan_slot_id and tractor.equipment.is_active
            and tractor.equipment.equipment_type.is_active and is_tractor(tractor.equipment)):
        return tractor
    return None


def _field_assignment_for_category(employee, role_code):
    primary = get_active_equipment_assignment(employee, role_code)
    if role_code not in ('driver', 'excavator_operator', 'crew_tractor'):
        return primary
    pairs = published_pairs(role_code)
    if primary:
        pairs = pairs.filter(employee=employee, equipment_id=primary.equipment_id,
                             shift_type=primary.shift_type)
    else:
        pairs = pairs.filter(secondary_employee=employee)
    slot = pairs.select_related('employee', 'secondary_employee').first()
    if not slot:
        return primary
    assignment = primary or get_active_equipment_assignment(slot.employee, role_code)
    if not (assignment and assignment.source_kind == EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN
            and assignment.equipment_id == slot.equipment_id and assignment.shift_type == slot.shift_type):
        return primary
    assignment.crew_slot_id = slot.pk
    assignment.crew_partner = slot.secondary_employee if primary else slot.employee
    return assignment


def validate_work_assignment(*, employee, role, equipment, shift_type, exclude_assignment=None):
    if role.code not in WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES:
        raise ValidationError('Для этой роли назначение техники не поддерживается.')
    if shift_type not in WorkShiftType.values:
        raise ValidationError('Выберите смену 1 или смену 2.')
    if not employee.is_active or employee.status not in {
        Employee.Status.ACTIVE,
        Employee.Status.NOT_ACTIVATED,
    }:
        raise ValidationError('Сотрудник неактивен.')
    if not employee_matches_work_role(employee, role):
        raise ValidationError('Производственная специализация сотрудника не соответствует выбранной роли.')
    validate_off_equipment_assignment(production_work_date(), [employee.pk])
    if not equipment_queryset_for_work_role(role.code).filter(id=equipment.id).exists():
        raise ValidationError('Выбранная техника не соответствует рабочей роли или неактивна.')
    validate_employee_equipment_organization(employee, equipment)

    conflict = EquipmentAssignment.objects.within_watch().filter(
        equipment=equipment,
        shift_type=shift_type,
        status=AssignmentStatus.ACCEPTED,
        ended_at__isnull=True,
        shift__isnull=True,
    ).exclude(employee=employee)
    if exclude_assignment:
        conflict = conflict.exclude(id=exclude_assignment.id)
    if conflict.exists():
        raise ValidationError('Эта техника уже назначена другому сотруднику в выбранной смене.')


def work_assignment_state(employee, assignment):
    if not assignment:
        return 'no_active_assignment'
    if not employee.is_active:
        return 'employee_inactive'
    if not assignment.role_id:
        return 'access_inactive'
    access_code = 'driver' if assignment.role.code == 'crew_tractor' else assignment.role.code
    if not employee.accesses.filter(
        role__code=access_code,
        is_active=True,
    ).exclude(status='deactivated').exists():
        return 'access_inactive'
    if not assignment.equipment.is_active:
        return 'equipment_inactive'
    has_conflicting_shift = EmployeeShift.objects.filter(
        equipment=assignment.equipment,
        closed_at__isnull=True,
    ).exclude(employee=employee).exists()
    if has_conflicting_shift:
        return 'assignment_conflict'
    return 'assigned'


def _emit_work_assignment_changed(assignment, action):
    bump_operational_state(
        f'EquipmentAssignment:{action}',
        event_type='personnel_assignment_changed',
        object_type='EquipmentAssignment',
        object_id=assignment.id if assignment else '',
        payload={
            'action': action,
            'employee_ids': [assignment.employee_id] if assignment else [],
            'equipment_ids': [assignment.equipment_id] if assignment else [],
            'shift_type': assignment.shift_type if assignment else '',
            'role_code': assignment.role.code if assignment and assignment.role_id else '',
        },
    )


@transaction.atomic
def set_active_equipment_assignment(*, employee, role, equipment, shift_type, assigned_by=None, now=None):
    now = now or timezone.now()
    employee = employee.__class__.objects.select_for_update().get(pk=employee.pk)
    equipment = Equipment.objects.select_for_update().get(pk=equipment.pk)
    _close_expired_watch_assignments(EquipmentAssignment.objects.filter(Q(employee=employee) | Q(equipment=equipment)), now)
    current = (
        EquipmentAssignment.objects.select_for_update()
        .filter(
            employee=employee,
            status__in=(AssignmentStatus.PENDING, AssignmentStatus.ACCEPTED),
            ended_at__isnull=True,
            shift__isnull=True,
            role__isnull=False,
            shift_type__isnull=False,
        )
        .select_related('role', 'equipment')
        .order_by('-assigned_at', '-id')
        .first()
    )
    validate_work_assignment(
        employee=employee,
        role=role,
        equipment=equipment,
        shift_type=shift_type,
        exclude_assignment=current,
    )
    if (
        current
        and current.status == AssignmentStatus.ACCEPTED
        and current.role_id == role.id
        and current.equipment_id == equipment.id
        and current.shift_type == shift_type
    ):
        return current, False

    open_assignments = list(
        EquipmentAssignment.objects.select_for_update()
        .filter(
            employee=employee,
            status__in=(AssignmentStatus.PENDING, AssignmentStatus.ACCEPTED),
            ended_at__isnull=True,
            shift__isnull=True,
            role__isnull=False,
            shift_type__isnull=False,
        )
    )
    for item in open_assignments:
        if item.status == AssignmentStatus.PENDING:
            item.status = AssignmentStatus.CANCELLED
        item.ended_at = now
        item.ended_by = assigned_by
    if open_assignments:
        EquipmentAssignment.objects.bulk_update(open_assignments, ['status', 'ended_at', 'ended_by'])

    try:
        assignment = EquipmentAssignment.objects.create(
            employee=employee,
            role=role,
            equipment=equipment,
            shift_type=shift_type,
            assigned_by=assigned_by,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=now,
        )
    except IntegrityError as error:
        raise ValidationError('Назначение конфликтует с другим активным назначением. Обновите страницу.') from error
    clear_assigned_reserves(production_work_date(now), [employee.pk], assigned_by, effective_at=now)
    _emit_work_assignment_changed(assignment, 'assigned')
    return assignment, True


@transaction.atomic
def clear_active_equipment_assignment(*, employee, assigned_by=None, now=None, role_code=None):
    now = now or timezone.now()
    employee.__class__.objects.select_for_update().get(pk=employee.pk)
    _close_expired_watch_assignments(EquipmentAssignment.objects.filter(employee=employee), now)
    assignment_queryset = (
        EquipmentAssignment.objects.select_for_update().filter(
            employee=employee,
            status__in=(AssignmentStatus.PENDING, AssignmentStatus.ACCEPTED),
            ended_at__isnull=True,
            shift__isnull=True,
            role__isnull=False,
            shift_type__isnull=False,
        )
        .select_related('role')
    )
    if role_code:
        assignment_queryset = assignment_queryset.filter(role__code=role_code)
    assignments = list(assignment_queryset)
    for assignment in assignments:
        if assignment.status == AssignmentStatus.PENDING:
            assignment.status = AssignmentStatus.CANCELLED
        assignment.ended_at = now
        assignment.ended_by = assigned_by
    if assignments:
        EquipmentAssignment.objects.bulk_update(assignments, ['status', 'ended_at', 'ended_by'])
        _emit_work_assignment_changed(assignments[0], 'cleared')
    return len(assignments)


def _notify_driver_assignment_changed(truck_id, state_version):
    """Разбудить нативного Водителя только после записи нового назначения."""
    from users.native_push import native_app_ids_for_role, notify_employee_devices

    try:
        shift = (
            EmployeeShift.objects
            .select_related('employee')
            .filter(equipment_id=truck_id, closed_at__isnull=True)
            .filter(Q(workplace_code='driver') | Q(
                workplace_code='', equipment__equipment_type__name='Самосвал',
            ))
            .order_by('-opened_at', '-id')
            .first()
        )
        if shift:
            notify_employee_devices(
                shift.employee,
                kind='driver_assignment_changed',
                state_version=str(state_version),
                app_ids=native_app_ids_for_role('driver'),
            )
    except Exception:
        logger.exception('Не удалось разбудить Водителя после изменения назначения.')


def _emit_assignment_changed(
        *, action, truck_id, excavator_ids, assignment_id=None,
        target_excavator_id=None, source_excavator_id=None, effective_at=None, from_free_bucket=False):
    if target_excavator_id and (from_free_bucket or action in {'assignment_pending', 'pending_cancelled'}):
        invalidate_complex_transfer(target_excavator_id)

    related_equipment_ids = {
        value for value in [
            truck_id,
            source_excavator_id,
            target_excavator_id,
            *excavator_ids,
        ] if value
    }
    equipment_numbers = dict(
        Equipment.objects
        .filter(id__in=related_equipment_ids)
        .values_list('id', 'garage_number')
    )
    state = bump_operational_state(
        f'HaulAssignment:{action}',
        event_type='assignment_changed',
        object_type='HaulAssignment',
        object_id=assignment_id or '',
        payload={
            'action': action,
            'truck_ids': [truck_id],
            'truck_number': str(equipment_numbers.get(truck_id, '') or ''),
            'excavator_ids': sorted({value for value in excavator_ids if value}),
            'source_excavator_id': source_excavator_id,
            'source_excavator_number': str(
                equipment_numbers.get(source_excavator_id, '') or ''
            ),
            'target_excavator_id': target_excavator_id,
            'target_excavator_number': str(
                equipment_numbers.get(target_excavator_id, '') or ''
            ),
            'effective_at': effective_at.isoformat() if effective_at else '',
        },
    )


    if from_free_bucket or action in {'assignment_pending', 'release_pending', 'pending_cancelled'}:
        transaction.on_commit(
            lambda: _notify_driver_assignment_changed(truck_id, state.version)
        )


def _cancel_assignments(assignments, now):
    changed = []
    for assignment in assignments:
        if assignment.status == AssignmentStatus.CANCELLED and assignment.ended_at:
            continue
        assignment.status = AssignmentStatus.CANCELLED
        assignment.ended_at = now
        changed.append(assignment)
    if changed:
        HaulAssignment.objects.bulk_update(changed, ['status', 'ended_at'])
    return changed


class FreeBucketStateConflict(ValidationError):
    """Отпечаток больше не соответствует текущей расстановке."""


class HaulAssignmentStateConflict(Exception):
    """Команда была сформирована по уже устаревшему состоянию самосвала."""

    def __init__(self, *, expected_state_id, actual_state_id):
        self.expected_state_id = expected_state_id
        self.actual_state_id = actual_state_id
        super().__init__('Состояние назначения самосвала изменилось.')


def haul_assignment_state_id(assignments):
    """Возвращает версию текущего диспетчерского решения по самосвалу.

    Открытая ожидающая команда новее принятого назначения и поэтому является
    состоянием, которое видит диспетчер. При равном времени порядок стабилен по
    первичному ключу.
    """
    latest = max(
        assignments,
        key=lambda item: (item.assigned_at, item.id or 0),
        default=None,
    )
    return latest.id if latest else 0


def _validate_haul_assignment_state(open_assignments, expected_state_id):
    if expected_state_id is None:
        return
    try:
        expected_state_id = int(expected_state_id)
    except (TypeError, ValueError):
        raise HaulAssignmentStateConflict(
            expected_state_id=expected_state_id,
            actual_state_id=haul_assignment_state_id(open_assignments),
        )
    actual_state_id = haul_assignment_state_id(open_assignments)
    if expected_state_id != actual_state_id:
        raise HaulAssignmentStateConflict(
            expected_state_id=expected_state_id,
            actual_state_id=actual_state_id,
        )


def projected_haul_assignments(*, for_update=False):
    """Одна целевая диспетчерская позиция на каждый самосвал.

    Это не активный рейс и не обязательно принятое водителем назначение. Здесь
    намеренно выбирается последняя открытая команда: ASSIGN показывает целевой
    комплекс сразу, RELEASE показывает гараж сразу.
    """
    queryset = (
        HaulAssignment.objects
        .filter(ended_at__isnull=True)
        .exclude(status=AssignmentStatus.CANCELLED)
        .select_related('truck', 'excavator')
        .order_by('truck_id', '-assigned_at', '-id')
    )
    if for_update:
        queryset = queryset.select_for_update()
    projected = {}
    for assignment in queryset:
        projected.setdefault(assignment.truck_id, assignment)
    return projected


def projected_haul_assignments_for_excavator(excavator, *, for_update=False):
    return [
        assignment
        for assignment in projected_haul_assignments(for_update=for_update).values()
        if (
            assignment.action == HaulAssignmentAction.ASSIGN
            and assignment.excavator_id == excavator.id
        )
    ]


def active_haul_handoffs(*, for_update=False):
    """Единая серверная выборка только фактически действующих переводов."""
    queryset = (
        HaulAssignmentHandoff.objects
        .filter(
            status=HaulAssignmentHandoffStatus.OPEN,
            resolved_at__isnull=True,
            target_assignment__action=HaulAssignmentAction.ASSIGN,
            target_assignment__status=AssignmentStatus.PENDING,
            target_assignment__ended_at__isnull=True,
            target_assignment__effective_at__isnull=False,
            source_assignment__truck_id=F('truck_id'),
            target_assignment__truck_id=F('truck_id'),
        )
        .exclude(source_excavator_id=F('target_assignment__excavator_id'))
    )
    if for_update:
        queryset = queryset.select_for_update(of=('self',))
    return queryset


def excavator_load_assignment_queryset(shift):
    """Карточки текущего экскаватора, включая обе стороны перевода."""
    if not shift or shift.closed_at or not shift.equipment_id:
        return HaulAssignment.objects.none()
    return (
        HaulAssignment.objects
        .filter(excavator_id=shift.equipment_id)
        .filter(
            Q(
                status=AssignmentStatus.ACCEPTED,
                ended_at__isnull=True,
            )
            | Q(
                status=AssignmentStatus.PENDING,
                ended_at__isnull=True,
                action=HaulAssignmentAction.ASSIGN,
                effective_at__isnull=False,
            )
        )
        .select_related('truck', 'truck__model', 'excavator')
        .order_by('truck__garage_number', '-assigned_at', '-id')
    )


def resolve_excavator_load_authority(
    *, truck_id, excavator_id, source_shift, requested_assignment_id=None, now=None,
):
    """Под блокировкой подтверждает право текущего или целевого экскаватора."""
    now = now or timezone.now()
    assignments = (
        HaulAssignment.objects
        .select_for_update(of=('self',))
        .select_related('truck', 'truck__model', 'excavator')
        .filter(truck_id=truck_id, excavator_id=excavator_id)
    )
    current = assignments.filter(
        status=AssignmentStatus.ACCEPTED,
        ended_at__isnull=True,
    ).first()
    if current:
        if (
            requested_assignment_id is not None
            and current.id != requested_assignment_id
        ):
            return None, None
        latest_open = (
            HaulAssignment.objects
            .select_for_update(of=('self',))
            .filter(truck_id=truck_id, ended_at__isnull=True)
            .exclude(status=AssignmentStatus.CANCELLED)
            .order_by('-assigned_at', '-id')
            .first()
        )
        outgoing_transition = None
        if latest_open and latest_open.id != current.id:
            if (
                latest_open.status != AssignmentStatus.PENDING
                or latest_open.effective_at is None
                or latest_open.effective_at <= now
            ):
                return None, None
            if (
                latest_open.action == HaulAssignmentAction.RELEASE
                and latest_open.excavator_id == current.excavator_id
            ):
                current.outgoing_transition_assignment = latest_open
            elif (
                latest_open.action == HaulAssignmentAction.ASSIGN
                and latest_open.excavator_id != current.excavator_id
            ):
                outgoing_transition = (
                    active_haul_handoffs(for_update=True)
                    .filter(
                        source_assignment=current,
                        source_shift=source_shift,
                        target_assignment=latest_open,
                    )
                    .first()
                )
                if not outgoing_transition:
                    return None, None
                current.outgoing_transition_assignment = latest_open
            else:
                return None, None
            current.is_outgoing_transition = True
        current.is_handoff_completion = False
        return current, outgoing_transition

    pending = assignments.filter(
        status=AssignmentStatus.PENDING,
        ended_at__isnull=True,
        action=HaulAssignmentAction.ASSIGN,
        effective_at__isnull=False,
    ).first()
    if not pending:
        return None, None
    handoffs = active_haul_handoffs(for_update=True).filter(
        truck_id=truck_id,
        target_assignment=pending,
        target_assignment__excavator_id=excavator_id,
    )
    if requested_assignment_id is not None:
        handoffs = handoffs.filter(target_assignment_id=requested_assignment_id)
    handoff = handoffs.first()
    if not handoff:
        if requested_assignment_id is None or pending.id != requested_assignment_id:
            return None, None
        latest_open = (
            HaulAssignment.objects.select_for_update(of=('self',))
            .filter(truck_id=truck_id, ended_at__isnull=True)
            .exclude(status=AssignmentStatus.CANCELLED)
            .order_by('-assigned_at', '-id')
            .first()
        )
        if latest_open is None or latest_open.id != pending.id:
            return None, None
        if HaulAssignment.objects.filter(
            truck_id=truck_id,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
        ).exclude(pk=pending.pk).exists():
            return None, None
    pending.is_handoff_completion = False
    pending.is_transfer_target = True
    return pending, handoff


def resolve_haul_handoffs_for_trip(trip, *, now=None):
    """Рейс целевого экскаватора атомарно применяет перевод досрочно."""
    now = now or timezone.now()
    handoff = (
        active_haul_handoffs(for_update=True)
        .select_related('target_assignment')
        .filter(
            truck_id=trip.truck_id,
            target_assignment__excavator_id=trip.excavator_id,
        )
        .order_by('-created_at', '-id')
        .first()
    )
    target = None
    if handoff:
        target = HaulAssignment.objects.select_for_update().get(pk=handoff.target_assignment_id)
    else:
        target = (
            HaulAssignment.objects.select_for_update()
            .filter(
                truck_id=trip.truck_id,
                excavator_id=trip.excavator_id,
                status=AssignmentStatus.PENDING,
                ended_at__isnull=True,
                action=HaulAssignmentAction.ASSIGN,
                effective_at__isnull=False,
            )
            .order_by('-assigned_at', '-id')
            .first()
        )
    if not target:
        return 0
    if (
        target.status != AssignmentStatus.PENDING
        or target.ended_at is not None
        or target.action != HaulAssignmentAction.ASSIGN
    ):
        return 0
    open_assignments = list(
        HaulAssignment.objects.select_for_update()
        .filter(truck_id=trip.truck_id, ended_at__isnull=True)
        .exclude(status=AssignmentStatus.CANCELLED)
    )
    latest_open = max(
        open_assignments,
        key=lambda item: (item.assigned_at or item.created_at, item.id or 0),
        default=None,
    )
    if latest_open is None or latest_open.id != target.id:
        return 0
    if not handoff and any(
        item.id != target.id and item.status == AssignmentStatus.ACCEPTED
        for item in open_assignments
    ):
        return 0
    _cancel_assignments([item for item in open_assignments if item.id != target.id], now)
    target.status = AssignmentStatus.ACCEPTED
    target.accepted_at = now
    target.save(update_fields=['status', 'accepted_at'])
    cancel_free_bucket_for_applied_assignment(truck_id=target.truck_id, excavator_id=target.excavator_id, at=now)
    if handoff:
        handoff.status = HaulAssignmentHandoffStatus.RESOLVED
        handoff.resolved_at = now
        handoff.resolved_by_trip = trip
        handoff.save(update_fields=['status', 'resolved_at', 'resolved_by_trip'])
    other_handoffs = HaulAssignmentHandoff.objects.filter(
        truck_id=trip.truck_id,
        status=HaulAssignmentHandoffStatus.OPEN,
        resolved_at__isnull=True,
    )
    if handoff:
        other_handoffs = other_handoffs.exclude(pk=handoff.pk)
    other_handoffs.update(
        status=HaulAssignmentHandoffStatus.EXPIRED,
        resolved_at=now,
        resolved_by_trip=None,
    )
    _emit_assignment_changed(
        action='transfer_completed_by_trip' if handoff else 'assignment_completed_by_trip',
        truck_id=trip.truck_id,
        excavator_ids=[item.excavator_id for item in open_assignments],
        assignment_id=target.id,
        target_excavator_id=target.excavator_id,
    )
    return 1


def expire_haul_handoffs_for_shift(shift, *, now=None):
    """Чистит только осиротевшие переходы; закрытие старой смены срок не отменяет."""
    if not shift:
        return 0
    now = now or timezone.now()
    return (
        HaulAssignmentHandoff.objects
        .filter(
            source_shift=shift,
            status=HaulAssignmentHandoffStatus.OPEN,
            resolved_at__isnull=True,
        )
        .exclude(
            target_assignment__status=AssignmentStatus.PENDING,
            target_assignment__ended_at__isnull=True,
        )
        .update(
            status=HaulAssignmentHandoffStatus.EXPIRED,
            resolved_at=now,
            resolved_by_trip=None,
        )
    )


def _handoff_source_shift(assignment):
    return (
        EmployeeShift.objects
        .filter(
            equipment_id=assignment.excavator_id,
            closed_at__isnull=True,
        )
        .filter(
            Q(workplace_code='excavator_operator')
            | Q(
                workplace_code='',
                equipment__equipment_type__name='Экскаватор',
            )
        )
        .order_by('-opened_at', '-id')
        .first()
    )


def _preserve_previous_loading_authority(
    *, previous_assignment, target_assignment,
):
    if not previous_assignment:
        return None
    if (
        target_assignment.action != HaulAssignmentAction.ASSIGN
        or previous_assignment.excavator_id == target_assignment.excavator_id
    ):
        return None
    source_shift = _handoff_source_shift(previous_assignment)
    if not source_shift:
        return None
    handoff, _ = HaulAssignmentHandoff.objects.get_or_create(
        truck_id=previous_assignment.truck_id,
        source_assignment=previous_assignment,
        target_assignment=target_assignment,
        source_excavator_id=previous_assignment.excavator_id,
        source_shift=source_shift,
        status=HaulAssignmentHandoffStatus.OPEN,
    )
    return handoff


def _expire_handoffs_for_target_assignments(assignments, now):
    target_ids = [item.id for item in assignments if item and item.id]
    if not target_ids:
        return 0
    return HaulAssignmentHandoff.objects.filter(
        target_assignment_id__in=target_ids,
        status=HaulAssignmentHandoffStatus.OPEN,
        resolved_at__isnull=True,
    ).update(
        status=HaulAssignmentHandoffStatus.EXPIRED,
        resolved_at=now,
        resolved_by_trip=None,
    )


def expire_invalid_haul_handoffs(*, now=None, truck_id=None):
    """Закрывает переходы, чьё целевое назначение уже не ожидает применения."""
    now = now or timezone.now()
    queryset = HaulAssignmentHandoff.objects.filter(
        status=HaulAssignmentHandoffStatus.OPEN,
        resolved_at__isnull=True,
    )
    if truck_id:
        queryset = queryset.filter(truck_id=truck_id)
    valid_ids = active_haul_handoffs().values('id')
    invalid_handoffs = queryset.exclude(id__in=valid_ids)
    if not invalid_handoffs.exists():
        return 0
    return invalid_handoffs.update(
        status=HaulAssignmentHandoffStatus.EXPIRED,
        resolved_at=now,
        resolved_by_trip=None,
    )


def validate_projected_excavator_state(assignments, expected_states):
    """Проверяет, что массовое действие применяется к видимому составу."""
    actual = {str(item.truck_id): item.id for item in assignments}
    try:
        expected = {
            str(int(truck_id)): int(state_id)
            for truck_id, state_id in (expected_states or {}).items()
        }
    except (AttributeError, TypeError, ValueError):
        expected = None
    if expected is None or expected != actual:
        raise HaulAssignmentStateConflict(
            expected_state_id=expected,
            actual_state_id=actual,
        )


def _set_device_assignment_time(assignment, recorded_at):
    if recorded_at is not None:
        # assigned_at is auto_now_add for legacy callers.
        HaulAssignment.objects.filter(pk=assignment.pk).update(assigned_at=recorded_at)
        assignment.assigned_at = recorded_at


def _check_device_assignment_history(truck, recorded_at):
    if recorded_at is None:
        return
    newer_history = HaulAssignment.objects.filter(truck=truck).filter(
        Q(assigned_at__gt=recorded_at) | Q(ended_at__gt=recorded_at)
    )
    if newer_history.exists():
        raise HaulAssignmentStateConflict(expected_state_id=None, actual_state_id=None)


@transaction.atomic
def schedule_haul_assignment(
    *, truck, excavator, assigned_by=None, now=None, expected_state_id=None, recorded_at=None,
    expected_free_bucket_id=None,
):
    now = now or timezone.now()
    lock_production_state()
    truck = Equipment.objects.select_for_update().get(pk=truck.pk)
    open_assignments = list(
        HaulAssignment.objects.select_for_update()
        .filter(truck=truck, ended_at__isnull=True)
        .exclude(status=AssignmentStatus.CANCELLED)
        .order_by('-assigned_at', '-id')
    )
    _validate_haul_assignment_state(open_assignments, expected_state_id)
    _check_device_assignment_history(truck,recorded_at)
    promote_free_bucket = False
    if expected_free_bucket_id is not None:
        # Версия назначения сама по себе не меняется при смене ковша или погрузке.
        now = timezone.now()
        bucket = active_free_bucket_acceptance_for_truck(truck, for_update=True, reservation_only=True, now=now)
        source = open_assignments[0] if open_assignments else None
        if (
            not bucket or str(bucket.pk) != str(expected_free_bucket_id)
            or not source or source.action != HaulAssignmentAction.ASSIGN
            or source.excavator_id in (excavator.pk, bucket.excavator_id)
        ):
            raise FreeBucketStateConflict('Расстановка или свободный ковш изменились. Проверьте положение самосвала.')
        promote_free_bucket = bucket.excavator_id == excavator.pk
    accepted = next((item for item in open_assignments if item.status == AssignmentStatus.ACCEPTED), None)
    current_pending = next((item for item in open_assignments if item.status == AssignmentStatus.PENDING), None)
    if (
        current_pending
        and current_pending.action == HaulAssignmentAction.ASSIGN
        and current_pending.excavator_id == excavator.id
    ):
        return current_pending, False
    pending_to_cancel = [item for item in open_assignments if item.status == AssignmentStatus.PENDING]
    _expire_handoffs_for_target_assignments(pending_to_cancel, now)
    cancelled = _cancel_assignments(pending_to_cancel, now)
    if accepted and accepted.excavator_id == excavator.id:
        if promote_free_bucket:
            cancel_free_bucket_for_applied_assignment(truck_id=truck.pk, excavator_id=excavator.pk, at=now)
        if cancelled:
            excavator_ids = [accepted.excavator_id, *(item.excavator_id for item in cancelled)]
            _emit_assignment_changed(
                action='pending_cancelled', truck_id=truck.id,
                excavator_ids=excavator_ids, assignment_id=accepted.id,
                target_excavator_id=accepted.excavator_id,
            )
        return accepted, False

    assignment = HaulAssignment.objects.create(
        truck=truck,
        excavator=excavator,
        assigned_by=assigned_by,
        action=HaulAssignmentAction.ASSIGN,
        status=AssignmentStatus.PENDING,
        effective_at=now if promote_free_bucket else haul_assignment_effective_at(truck, now),
    )
    _set_device_assignment_time(assignment, now if promote_free_bucket else recorded_at)
    if promote_free_bucket:
        # Временный и постоянный получатель совпали. Публикуем только итог,
        # без промежуточного таймера и права на погрузку у прошлого экскаватора.
        return apply_pending_haul_assignment(assignment.pk, now=now, from_free_bucket=True), True
    _preserve_previous_loading_authority(
        previous_assignment=accepted,
        target_assignment=assignment,
    )
    excavator_ids = [
        excavator.id,
        getattr(accepted, 'excavator_id', None),
        *(item.excavator_id for item in cancelled),
    ]
    _emit_assignment_changed(
        action='assignment_pending', truck_id=truck.id,
        excavator_ids=excavator_ids, assignment_id=assignment.id,
        source_excavator_id=getattr(accepted, 'excavator_id', None),
        target_excavator_id=excavator.id,
        effective_at=assignment.effective_at,
    )
    return assignment, True


@transaction.atomic
def schedule_haul_release(*, truck, assigned_by=None, now=None, expected_state_id=None, recorded_at=None):
    now = now or timezone.now()
    lock_production_state()
    truck = Equipment.objects.select_for_update().get(pk=truck.pk)
    open_assignments = list(
        HaulAssignment.objects.select_for_update(of=('self',))
        .filter(truck=truck, ended_at__isnull=True)
        .exclude(status=AssignmentStatus.CANCELLED)
        .select_related('excavator')
        .order_by('-assigned_at', '-id')
    )
    _validate_haul_assignment_state(open_assignments, expected_state_id)
    _check_device_assignment_history(truck,recorded_at)
    accepted = next((item for item in open_assignments if item.status == AssignmentStatus.ACCEPTED), None)
    pending = [item for item in open_assignments if item.status == AssignmentStatus.PENDING]
    current_pending = pending[0] if pending else None
    if current_pending and current_pending.action == HaulAssignmentAction.RELEASE:
        return current_pending, False
    source = accepted or (pending[0] if pending else None)
    _expire_handoffs_for_target_assignments(pending, now)
    _cancel_assignments(pending, now)
    if not source:
        return None, False

    assignment = HaulAssignment.objects.create(
        truck=truck,
        excavator=source.excavator,
        assigned_by=assigned_by,
        action=HaulAssignmentAction.RELEASE,
        status=AssignmentStatus.PENDING,
        effective_at=haul_assignment_effective_at(truck, now),
    )
    _set_device_assignment_time(assignment,recorded_at)
    _emit_assignment_changed(
        action='release_pending', truck_id=truck.id,
        excavator_ids=[source.excavator_id], assignment_id=assignment.id,
        effective_at=assignment.effective_at,
    )
    return assignment, True


@transaction.atomic
def notify_excavator_assignment_changed(assignment, *, released, previous_excavator_ids=()):
    """Сообщает машинисту, что ему дали или забрали самосвал.

    Внутри приложения об этом уже говорит звук и сообщение на экране, но при
    свёрнутом приложении человек ничего не узнает и может ждать машину,
    которую у него забрали. Ошибки отправки проглатываются: уведомление не
    должно ломать саму расстановку.
    """
    from shifts.models import EmployeeShift
    from users.webpush import notify_employee

    try:
        truck_number = (
            getattr(assignment.truck, 'garage_number', '') or 'без номера'
        )
        # При снятии назначение уже закрыто, поэтому берём экскаваторы, которые
        # были заняты этим самосвалом до применения.
        excavator_ids = (
            list(previous_excavator_ids)
            if released
            else [assignment.excavator_id]
        )
        for excavator_id in {item for item in excavator_ids if item}:
            shift = (
                EmployeeShift.objects
                .select_related('employee')
                .filter(equipment_id=excavator_id, closed_at__isnull=True)
                .filter(
                    Q(workplace_code='excavator_operator')
                    | Q(workplace_code='', equipment__equipment_type__name='Экскаватор')
                )
                .order_by('-opened_at')
                .first()
            )
            if not shift or not shift.employee_id:
                continue
            if released:
                title = 'Самосвал снят'
                body = f'{truck_number} больше не закреплён за вами.'
            else:
                title = 'Назначен самосвал'
                body = f'{truck_number} закреплён за вашим экскаватором.'
            notify_employee(
                shift.employee,
                title=title,
                body=body,
                url='/excavator/work/',
                tag='excavator-assignment',
                kind='excavator_assignment_released' if released else 'excavator_assignment_added',
            )
    except Exception:
        logger.exception('Не удалось отправить машинисту уведомление о назначении.')


def apply_pending_haul_assignment(assignment_id, *, now=None, from_free_bucket=False):
    # select_for_update требует активную транзакцию — без неё Django отказывает
    # запросом, а не блокировкой. Раньше функция вызывалась без transaction.atomic,
    # и это молчало, пока не появилось первое просроченное назначение: тогда
    # опрос состояния (дергает эту функцию каждые 5 секунд) стал падать 500-й
    # ошибкой у всех, кто в приложениях, — не только у того, чьё назначение.
    now = now or timezone.now()
    with transaction.atomic():
        lock_production_state()
        pending_truck_id = (
            HaulAssignment.objects
            .filter(
                id=assignment_id,
                status=AssignmentStatus.PENDING,
                ended_at__isnull=True,
            )
            .values_list('truck_id', flat=True)
            .first()
        )
        if not pending_truck_id:
            return None
        # Единый порядок всех команд: сначала блокируем самосвал, затем его
        # назначения. Это сериализует таймер, принятие водителем, DnD
        # диспетчера и отправку рейса экскаваторщиком.
        Equipment.objects.select_for_update().get(pk=pending_truck_id)
        pending = (
            HaulAssignment.objects.select_for_update()
            .filter(id=assignment_id, status=AssignmentStatus.PENDING, ended_at__isnull=True)
            .first()
        )
        if not pending:
            return None

        open_assignments = list(
            HaulAssignment.objects.select_for_update()
            .filter(truck_id=pending.truck_id, ended_at__isnull=True)
            .exclude(status=AssignmentStatus.CANCELLED)
            .order_by('-assigned_at', '-id')
        )
        handoffs = list(
            HaulAssignmentHandoff.objects.select_for_update(of=('self',)).filter(
                target_assignment=pending,
                status=HaulAssignmentHandoffStatus.OPEN,
                resolved_at__isnull=True,
            )
        )
        excavator_ids = [item.excavator_id for item in open_assignments]
        if pending.action == HaulAssignmentAction.RELEASE:
            _cancel_assignments(open_assignments, now)
            applied_action = 'release_applied'
        else:
            _cancel_assignments([item for item in open_assignments if item.id != pending.id], now)
            pending.status = AssignmentStatus.ACCEPTED
            pending.accepted_at = now
            pending.save(update_fields=['status', 'accepted_at'])
            applied_action = 'assignment_applied'
        cancel_free_bucket_for_applied_assignment(
            truck_id=pending.truck_id,
            excavator_id=pending.excavator_id if pending.action != HaulAssignmentAction.RELEASE else None,
            at=now,
        )
        if handoffs:
            HaulAssignmentHandoff.objects.filter(pk__in=[item.pk for item in handoffs]).update(
                status=HaulAssignmentHandoffStatus.EXPIRED,
                resolved_at=now,
                resolved_by_trip=None,
            )

    # Уведомления — за пределами блокировки: сетевой вызов внутри select_for_update
    # держал бы строки взаперти, пока не ответит сервер уведомлений.
    _emit_assignment_changed(
        action=applied_action, truck_id=pending.truck_id,
        excavator_ids=excavator_ids, assignment_id=pending.id,
        from_free_bucket=from_free_bucket,
        target_excavator_id=(
            pending.excavator_id
            if pending.action != HaulAssignmentAction.RELEASE
            else None
        ),
    )

    def notify_excavator():
        notify_excavator_assignment_changed(
            pending,
            released=pending.action == HaulAssignmentAction.RELEASE,
            previous_excavator_ids=excavator_ids,
        )

    if from_free_bucket:
        # Команда диспетчера ещё держит блокировки внешней транзакции.
        transaction.on_commit(notify_excavator)
    else:
        notify_excavator()
    return pending


def accept_haul_assignment_now(assignment_id, *, truck_id, at=None):
    """«ПРИНЯТЬ» у водителя = «Перейти сейчас» (решение 136, решение владельца 02.10.2026).

    Водитель уже стоит под новым экскаватором — перевод применяется временем его
    нажатия, а не через 5 минут; срок остаётся только для молчания (решения 137/138).
    Время нажатия не может быть раньше самого назначения. Возвращает
    (назначение, применено ли сейчас); уже применённое по сроку, отменённое или
    заменённое назначение возвращается как есть — это не ошибка.
    """
    at = at or timezone.now()
    with transaction.atomic():
        lock_production_state()
        Equipment.objects.select_for_update().get(pk=truck_id)
        assignment = (
            HaulAssignment.objects.select_for_update()
            .filter(id=assignment_id, truck_id=truck_id)
            .first()
        )
        if not assignment or assignment.status != AssignmentStatus.PENDING or assignment.ended_at:
            return assignment, False
        at = max(at, assignment.assigned_at)
        assignment.effective_at = at
        assignment.save(update_fields=['effective_at'])
        applied = apply_pending_haul_assignment(assignment.id, now=at)
    return (applied or assignment), bool(applied)


def reconcile_due_haul_assignments(*, truck_id=None, now=None):
    now = now or timezone.now()
    due = HaulAssignment.objects.filter(
        status=AssignmentStatus.PENDING,
        ended_at__isnull=True,
        effective_at__isnull=False,
        effective_at__lte=now,
    )
    if truck_id:
        due = due.filter(truck_id=truck_id)
    applied = 0
    for assignment_id in due.order_by('effective_at', 'id').values_list('id', flat=True):
        if apply_pending_haul_assignment(assignment_id, now=now):
            applied += 1
    expire_invalid_haul_handoffs(now=now, truck_id=truck_id)
    return applied


RECONCILE_INTERVAL_SECONDS = 5


def _reconcile_lock_path():
    database = connection.settings_dict
    identity = '|'.join(
        str(database.get(field) or '')
        for field in ('ENGINE', 'HOST', 'PORT', 'NAME')
    )
    digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f'accounting-mvp-due-reconcile-v1-{digest}.lock'


RECONCILE_LOCK_PATH = _reconcile_lock_path()
RECONCILE_PROCESS_ONLY = object()
_reconcile_gate = threading.Lock()
_reconcile_next_check = 0.0
_reconcile_running = False


def _acquire_reconcile_process_gate():
    global _reconcile_next_check, _reconcile_running

    now = time.monotonic()
    with _reconcile_gate:
        if _reconcile_running or now < _reconcile_next_check:
            return False
        _reconcile_running = True
        _reconcile_next_check = now + RECONCILE_INTERVAL_SECONDS
    return True


def _release_reconcile_process_gate():
    global _reconcile_running

    with _reconcile_gate:
        _reconcile_running = False


def _acquire_reconcile_server_gate():
    try:
        RECONCILE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        lock_file = RECONCILE_LOCK_PATH.open('a+b')
    except OSError:
        return RECONCILE_PROCESS_ONLY
    locked = False
    try:
        if not locks.lock(lock_file, locks.LOCK_EX | locks.LOCK_NB):
            lock_file.close()
            return None
        locked = True
        lock_file.seek(0)
        try:
            next_check = float(lock_file.read().decode('ascii').strip() or 0)
        except (UnicodeDecodeError, ValueError):
            next_check = 0
        if time.time() < next_check:
            locks.unlock(lock_file)
            locked = False
            lock_file.close()
            return None
        return lock_file
    except OSError:
        if locked:
            try:
                locks.unlock(lock_file)
            except OSError:
                pass
        try:
            lock_file.close()
        except OSError:
            pass
        return RECONCILE_PROCESS_ONLY


def _release_reconcile_server_gate(lock_file):
    try:
        try:
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(
                f'{time.time() + RECONCILE_INTERVAL_SECONDS:.6f}'.encode('ascii')
            )
            lock_file.flush()
            os.fsync(lock_file.fileno())
        except OSError:
            pass
    finally:
        try:
            locks.unlock(lock_file)
        except OSError:
            pass
        try:
            lock_file.close()
        except OSError:
            pass


def reconcile_due_haul_assignments_throttled():
    if not _acquire_reconcile_process_gate():
        return 0
    try:
        lock_file = _acquire_reconcile_server_gate()
        if lock_file is None:
            return 0
        try:
            return reconcile_due_haul_assignments()
        finally:
            if lock_file is not RECONCILE_PROCESS_ONLY:
                _release_reconcile_server_gate(lock_file)
    finally:
        _release_reconcile_process_gate()

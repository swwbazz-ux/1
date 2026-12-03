"""Machine credentials backed by a non-person actor for the existing shift journal."""

import re
import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.production_time import production_shift_context, production_shift_label
from references.models import Equipment

from .models import Employee, EmployeeAccess, Role


MACHINE_ACTOR_PREFIX = '@excavator:'
MACHINE_SESSION_KEY = 'contractor_excavator_id'
MACHINE_NUMBERS = {'528', '530'}
MACHINE_ROLE = 'excavator_operator'
PIN_PATTERN = re.compile(r'[0-9]{8}')


def machine_actor_key(equipment_id):
    return f'{MACHINE_ACTOR_PREFIX}{equipment_id}'


def is_machine_actor(employee):
    return employee.personnel_number.startswith(MACHINE_ACTOR_PREFIX)


def personnel_only(queryset):
    return queryset.exclude(personnel_number__startswith=MACHINE_ACTOR_PREFIX)


def personnel_accesses_only(queryset):
    return queryset.exclude(employee__personnel_number__startswith=MACHINE_ACTOR_PREFIX)


def machine_slot(equipment):
    number = re.sub(r'[\s\-‑–]+', '', equipment.garage_number).upper()
    match = re.fullmatch(r'(?:ТМС|TMS)(528|530)', number)
    if (
        not match
        or equipment.equipment_type.name != 'Экскаватор'
        or not equipment.is_active
        or equipment.is_own
        or not equipment.contractor_organization_id
        or not equipment.contractor_organization.is_valid_on(timezone.localdate())
    ):
        return None
    return match[1]


def eligible_machine_queryset():
    return Equipment.objects.select_related('equipment_type', 'contractor_organization').filter(
        is_active=True,
        is_own=False,
        equipment_type__name='Экскаватор',
        contractor_organization__is_active=True,
    )


def machine_for_slot(slot):
    if slot not in MACHINE_NUMBERS:
        return None
    matches = [equipment for equipment in eligible_machine_queryset() if machine_slot(equipment) == slot]
    return matches[0] if len(matches) == 1 else None


def machine_for_session(request, access):
    if not is_machine_actor(access.employee) or access.role.code != MACHINE_ROLE:
        return None
    equipment_id = request.session.get(MACHINE_SESSION_KEY)
    if not equipment_id or access.employee.personnel_number != machine_actor_key(equipment_id):
        return None
    equipment = eligible_machine_queryset().filter(pk=equipment_id).first()
    return equipment if equipment and machine_slot(equipment) else None


@dataclass(frozen=True)
class MachineWorkplace:
    equipment: Equipment
    shift_type: str

    @property
    def work_shift_label(self):
        return production_shift_label(self.shift_type)


def machine_workplace(request, access):
    equipment = machine_for_session(request, access)
    if equipment:
        return MachineWorkplace(equipment, production_shift_context().shift_type)
    return None


def machine_login_path(request):
    slot = request.session.get('contractor_excavator_slot')
    return reverse('machine_excavator_login', args=[slot]) if slot in MACHINE_NUMBERS else None


def machine_access_queryset(equipment):
    return EmployeeAccess.objects.filter(
        employee__personnel_number=machine_actor_key(equipment.pk),
        role__code=MACHINE_ROLE,
    )


@transaction.atomic
def set_machine_access(equipment, *, enabled):
    from core.db_locks import lock_idempotency_key

    # Keep the journal associated with the same actor when a PIN is reset.
    lock_idempotency_key('contractor_machine_pin', str(equipment.pk))
    employee = Employee.objects.select_for_update().filter(
        personnel_number=machine_actor_key(equipment.pk),
    ).first()
    Equipment.objects.select_for_update(of=('self',)).get(pk=equipment.pk)
    equipment.refresh_from_db()
    slot = machine_slot(equipment)
    if not slot or machine_for_slot(slot) != equipment:
        raise ValidationError('ТМС отсутствует, отключена или её гаражный номер неоднозначен.')
    if not employee:
        if not enabled:
            return None
        employee = Employee.objects.create(
            full_name=equipment.garage_number,
            personnel_number=machine_actor_key(equipment.pk),
            status=Employee.Status.ACTIVE,
        )
    role = Role.objects.get(code=MACHINE_ROLE, is_active=True)
    access, _ = EmployeeAccess.objects.select_for_update().get_or_create(employee=employee, role=role)
    pin = f'{secrets.randbelow(100_000_000):08d}' if enabled else None
    access.access_code = make_password(pin)
    access.status = EmployeeAccess.Status.ACTIVATED if enabled else EmployeeAccess.Status.DEACTIVATED
    access.is_active = enabled
    access.last_login_at = timezone.now()
    access.activated_at = access.last_login_at if enabled else access.activated_at
    access.deactivated_at = None if enabled else access.last_login_at
    access.blocked_at = None
    access.block_reason = ''
    access.save()
    return pin


@transaction.atomic
def sign_in_to_machine(request, equipment, pin):
    from .active_role import activate_role_session

    candidates = list(machine_access_queryset(equipment).values('pk', 'employee_id')[:2])
    if len(candidates) != 1:
        return 'invalid'
    candidate = candidates[0]
    Employee.objects.select_for_update().get(pk=candidate['employee_id'])
    access = (
        EmployeeAccess.objects.select_for_update(of=('self',))
        .select_related('employee', 'role')
        .get(pk=candidate['pk'])
    )
    if not access.is_active or access.status != EmployeeAccess.Status.ACTIVATED or not access.role.is_active:
        return 'invalid'
    if not access.employee.is_active or access.employee.status != Employee.Status.ACTIVE:
        return 'invalid'
    equipment = eligible_machine_queryset().filter(pk=equipment.pk).first()
    if not equipment or not machine_slot(equipment):
        return 'invalid'
    now = timezone.now()
    if access.blocked_at and now < access.blocked_at + timedelta(minutes=10):
        return 'retry'
    if not PIN_PATTERN.fullmatch(pin) or not check_password(pin, access.access_code):
        # Store the cooldown in the database so parallel workers share one limit.
        failures = int(access.block_reason) if access.block_reason.isdecimal() and not access.blocked_at else 0
        access.block_reason = str(failures + 1)
        access.blocked_at = now if failures >= 4 else None
        access.save(update_fields=['blocked_at', 'block_reason'])
        return 'invalid'
    access.blocked_at = None
    access.block_reason = ''
    access.save(update_fields=['blocked_at', 'block_reason'])
    request.session.flush()
    activate_role_session(request, access)
    request.session[MACHINE_SESSION_KEY] = equipment.pk
    request.session['contractor_excavator_slot'] = machine_slot(equipment)
    request.session.set_expiry(int(timedelta(hours=24).total_seconds()))
    return 'ok'

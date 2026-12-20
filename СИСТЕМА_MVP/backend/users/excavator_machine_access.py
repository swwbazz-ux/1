"""Machine credentials backed by a non-person actor for the existing shift journal."""

import re
import secrets
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass
from datetime import timedelta
from json import dumps

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.core.cache import cache
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from core.production_time import production_shift_bounds, production_shift_context, production_shift_label
from references.models import Equipment
from shifts.models import EmployeeShift, ShiftType

from .models import Employee, EmployeeAccess, Role
from .auth_journal import login_denied, login_succeeded


MACHINE_ACTOR_PREFIX = '@excavator:'
BOARD_ACTOR_PREFIX = '@contractor-board:'
MACHINE_SESSION_KEY = 'contractor_excavator_id'
MACHINE_NUMBERS = {'528', '530'}
MACHINE_ROLE = 'excavator_operator'
PIN_PATTERN = re.compile(r'[0-9]{8}')
SHIFT_PIN_LENGTH = 6
OLD_SHIFT_PIN_LENGTH = 10
SHIFT_PIN_PATTERN = re.compile(rf'(?:[0-9]{{{SHIFT_PIN_LENGTH}}}|[0-9]{{{OLD_SHIFT_PIN_LENGTH}}})')
SHIFT_PIN_PREFIX = 'contractor-pin-v2$'
SHIFT_ACTOR_PATTERN = re.compile(r'@excavator:([1-9][0-9]*):([1-9][0-9]*):(day|night)')
MAX_LOGIN_FAILURES = 10
LOGIN_WINDOW_SECONDS = 300


def machine_actor_key(equipment_id):
    return f'{MACHINE_ACTOR_PREFIX}{equipment_id}'


def shift_actor_key(equipment, shift_type):
    return f'{machine_actor_key(equipment.pk)}:{equipment.contractor_organization_id}:{shift_type}'


def is_machine_actor(employee):
    return employee.personnel_number.startswith(MACHINE_ACTOR_PREFIX)


def personnel_only(queryset):
    return queryset.exclude(
        Q(personnel_number__startswith=MACHINE_ACTOR_PREFIX) | Q(personnel_number__startswith=BOARD_ACTOR_PREFIX)
    )


def personnel_accesses_only(queryset):
    return queryset.exclude(
        Q(employee__personnel_number__startswith=MACHINE_ACTOR_PREFIX)
        | Q(employee__personnel_number__startswith=BOARD_ACTOR_PREFIX)
    )


def machine_is_eligible(equipment):
    return bool(
        equipment.equipment_type.name == 'Экскаватор'
        and equipment.equipment_type.is_active
        and equipment.is_active
        and equipment.archived_at is None
        and not equipment.is_own
        and equipment.contractor_organization_id
        and equipment.contractor_organization.is_valid_on(timezone.localdate())
    )


def machine_slot(equipment):
    """Resolve the two previously distributed machine-specific links."""
    number = re.sub(r'[\s\-‑–]+', '', equipment.garage_number).upper()
    match = re.fullmatch(r'(?:ТМС|TMS)(528|530)', number)
    return match[1] if match else None


def contractor_excavator_queryset():
    return Equipment.objects.select_related('equipment_type', 'contractor_organization').filter(
        is_own=False,
        equipment_type__name='Экскаватор',
        equipment_type__is_active=True,
        contractor_organization__is_active=True,
    )


def eligible_machine_queryset():
    return contractor_excavator_queryset().filter(is_active=True, archived_at__isnull=True)


def archived_machine_open_shifts(equipment):
    return EmployeeShift.objects.filter(equipment=equipment, closed_at__isnull=True).filter(
        Q(workplace_code=MACHINE_ROLE) | Q(workplace_code=''),
    )


def machine_for_slot(slot):
    if slot not in MACHINE_NUMBERS:
        return None
    candidates = contractor_excavator_queryset().filter(
        Q(is_active=True) | Q(archived_at__isnull=False),
    )
    matches = [
        equipment for equipment in candidates
        if machine_slot(equipment) == slot
        and equipment.contractor_organization.is_valid_on(timezone.localdate())
        and (
            machine_is_eligible(equipment)
            or (equipment.archived_at and archived_machine_open_shifts(equipment).filter(
                employee__personnel_number=machine_actor_key(equipment.pk),
            ).exists())
        )
    ]
    return matches[0] if len(matches) == 1 else None


def machine_available_to_actor(equipment_id, employee):
    equipment = contractor_excavator_queryset().filter(pk=equipment_id).first()
    if not equipment or not equipment.contractor_organization.is_valid_on(timezone.localdate()):
        return None

    actor_key = employee.personnel_number
    shift_actor = SHIFT_ACTOR_PATTERN.fullmatch(actor_key)
    if shift_actor:
        if actor_key != shift_actor_key(equipment, shift_actor[3]):
            return None
    elif actor_key != machine_actor_key(equipment.pk) or not machine_slot(equipment):
        return None

    if machine_is_eligible(equipment):
        return equipment
    if equipment.archived_at:
        open_shifts = archived_machine_open_shifts(equipment).filter(employee=employee)
        if shift_actor:
            open_shifts = open_shifts.filter(shift_type=shift_actor[3])
        if open_shifts.exists():
            return equipment
    return None


def machine_for_session(request, access):
    equipment_id = request.session.get(MACHINE_SESSION_KEY)
    if access.role.code != MACHINE_ROLE or not equipment_id or not is_machine_actor(access.employee):
        return None
    return machine_available_to_actor(equipment_id, access.employee)


@dataclass(frozen=True)
class MachineWorkplace:
    equipment: Equipment
    shift_type: str

    @property
    def work_shift_label(self):
        return production_shift_label(self.shift_type)


def machine_workplace(request, access, *, occurred_at=None):
    equipment = machine_for_session(request, access)
    if equipment:
        shift_actor = SHIFT_ACTOR_PATTERN.fullmatch(access.employee.personnel_number)
        shift_type = shift_actor[3] if shift_actor else production_shift_context(occurred_at).shift_type
        return MachineWorkplace(equipment, shift_type)
    return None


def unconfirmed_machine_opening_ids(equipment, *, now):
    """Project only a current, machine-bound rejection in the visible fleet."""
    from core.models import OfflineFieldEvent, OfflineFieldEventStatus

    period = production_shift_context(now)
    keys = {
        row.pk: shift_actor_key(row, period.shift_type)
        for row in equipment if row.contractor_organization_id and not row.is_own
    }
    if not keys:
        return set()
    started_at, ended_at = production_shift_bounds(period.production_date, period.shift_type)
    recorded_shift = EmployeeShift.objects.filter(equipment_id=OuterRef('equipment_id')).filter(
        Q(closed_at__isnull=True)
        | Q(shift_type=period.shift_type, opened_at__gte=OuterRef('occurred_at'), opened_at__lt=ended_at),
    )
    receipts = OfflineFieldEvent.objects.filter(
        equipment_id__in=keys,
        equipment__contractor_organization__is_active=True,
        event_type='excavator.shift.opened',
        role_code=MACHINE_ROLE,
        status=OfflineFieldEventStatus.CONFLICT,
        error_code='assignment_not_available',
        access__is_active=True,
        access__status=EmployeeAccess.Status.ACTIVATED,
        access__role__code=MACHINE_ROLE,
        access__role__is_active=True,
        actor=F('access__employee_id'),
        actor__is_active=True,
        actor__status=Employee.Status.ACTIVE,
        occurred_at__gte=started_at,
        occurred_at__lte=now,
        received_at__gte=started_at,
        received_at__lte=now,
    ).filter(
        Q(equipment__contractor_organization__contract_valid_from__isnull=True)
        | Q(equipment__contractor_organization__contract_valid_from__lte=period.local_datetime.date()),
        Q(equipment__contractor_organization__contract_valid_until__isnull=True)
        | Q(equipment__contractor_organization__contract_valid_until__gte=period.local_datetime.date()),
        ~Exists(recorded_shift),
    ).order_by().values_list('equipment_id', 'actor__personnel_number').distinct()
    return {equipment_id for equipment_id, actor_key in receipts if keys[equipment_id] == actor_key}


def machine_login_path(request):
    if request.session.get(MACHINE_SESSION_KEY):
        slot = request.session.get('contractor_excavator_slot')
        if slot in MACHINE_NUMBERS:
            return reverse('machine_excavator_legacy_login', args=[slot])
        return reverse('machine_excavator_login')
    return None


def machine_access_queryset(equipment, shift_type=None):
    key = shift_actor_key(equipment, shift_type) if shift_type else machine_actor_key(equipment.pk)
    return EmployeeAccess.objects.filter(
        employee__personnel_number=key,
        role__code=MACHINE_ROLE,
    )


def _pin_digest(pin):
    return SHIFT_PIN_PREFIX + salted_hmac('excavator-machine-shift-pin-v2', pin, algorithm='sha256').hexdigest()


def _pin_match(digest):
    return Q(access_code=digest) | Q(access_code__startswith=f'{digest}$')


def _shift_pin_cipher():
    key = salted_hmac('excavator-machine-shift-pin-encryption', '', algorithm='sha256').digest()
    return AESGCM(key)


def _protected_shift_pin(pin, digest, actor_key):
    nonce = secrets.token_bytes(12)
    # Five bytes preserve all ten decimal digits and fit the existing 128-character field.
    value = int(pin).to_bytes(5, 'big')
    encrypted = _shift_pin_cipher().encrypt(nonce, value, actor_key.encode())
    return f'{digest}${urlsafe_b64encode(nonce + encrypted).decode()}'


def read_contractor_pin(code, actor_key):
    digest, separator, encrypted = code.rpartition('$')
    if not separator or not digest.startswith(SHIFT_PIN_PREFIX):
        return None
    try:
        packed = urlsafe_b64decode(encrypted)
        value = _shift_pin_cipher().decrypt(packed[:12], packed[12:], actor_key.encode())
    except (ValueError, InvalidTag):
        return None
    # Older records also store an integer. The digest identifies its original width.
    number = int.from_bytes(value, 'big')
    for width in (SHIFT_PIN_LENGTH, OLD_SHIFT_PIN_LENGTH):
        pin = str(number).zfill(width)
        if len(pin) == width and constant_time_compare(_pin_digest(pin), digest):
            return pin
    return None


def shift_pin_state(equipment, shift_type):
    access = machine_access_queryset(equipment, shift_type).filter(is_active=True).first()
    if not access:
        return False, None
    return True, read_contractor_pin(access.access_code, shift_actor_key(equipment, shift_type))


def _save_pin_state(access, *, code, enabled):
    access.access_code = code
    access.status = EmployeeAccess.Status.ACTIVATED if enabled else EmployeeAccess.Status.DEACTIVATED
    access.is_active = enabled
    access.last_login_at = timezone.now()
    access.activated_at = access.last_login_at if enabled else access.activated_at
    access.deactivated_at = None if enabled else access.last_login_at
    access.blocked_at = None
    access.block_reason = ''
    access.save()


def _issue_shift_pin(role, equipment, shift_type, employee):
    if not employee:
        employee = Employee.objects.create(
            full_name=equipment.garage_number,
            personnel_number=shift_actor_key(equipment, shift_type),
            status=Employee.Status.ACTIVE,
        )
    access, _ = EmployeeAccess.objects.select_for_update().get_or_create(employee=employee, role=role)
    return issue_contractor_pin(access, employee.personnel_number)


def issue_contractor_pin(access, actor_key):
    """Caller holds lock_machine_pin_changes for both machine and board PINs."""
    for _ in range(20):
        pin = f'{secrets.randbelow(10 ** SHIFT_PIN_LENGTH):0{SHIFT_PIN_LENGTH}d}'
        digest = _pin_digest(pin)
        if not EmployeeAccess.objects.filter(_pin_match(digest)).exists():
            code = _protected_shift_pin(pin, digest, actor_key)
            _save_pin_state(access, code=code, enabled=True)
            return pin
    raise ValidationError('Не удалось выдать уникальный PIN. Повторите операцию.')


def disable_contractor_pin(access):
    _save_pin_state(access, code=make_password(None), enabled=False)


def matching_contractor_pins(pin):
    return EmployeeAccess.objects.filter(_pin_match(_pin_digest(pin)))


def lock_machine_pin_changes():
    from core.db_locks import lock_idempotency_key

    lock_idempotency_key('contractor_machine_pin', 'global-v2')


def machine_pin_revision(equipment):
    actor_keys = [machine_actor_key(equipment.pk), *(shift_actor_key(equipment, shift) for shift in ShiftType.values)]
    credentials = EmployeeAccess.objects.filter(
        employee__personnel_number__in=actor_keys, role__code=MACHINE_ROLE,
    ).order_by('pk').values_list('pk', 'access_code', 'status', 'is_active')
    state = dumps([equipment.pk, equipment.contractor_organization_id, list(credentials)])
    return salted_hmac('excavator-machine-pin-revision', state, algorithm='sha256').hexdigest()


@transaction.atomic
def change_machine_pins(equipment, *, action, shift_types=(), expected_revision=None):
    # PINs are unique across the shared login page. All issuance is serialized
    # before inspecting existing digests, even when admins edit different machines.
    lock_machine_pin_changes()
    keys = [machine_actor_key(equipment.pk), *(shift_actor_key(equipment, s) for s in ShiftType.values)]
    employees = {
        item.personnel_number: item
        for item in Employee.objects.select_for_update().filter(personnel_number__in=keys).order_by('pk')
    }
    if not Equipment.objects.select_for_update(of=('self',)).filter(pk=equipment.pk).exists():
        raise ValidationError('Карточка экскаватора удалена.')
    original_contractor = equipment.contractor_organization_id
    equipment.refresh_from_db()
    if original_contractor != equipment.contractor_organization_id or not machine_is_eligible(equipment):
        raise ValidationError('Карточка техники изменилась. Проверьте подрядчика и допуск машины.')
    if expected_revision is not None and not constant_time_compare(expected_revision, machine_pin_revision(equipment)):
        raise ValidationError('Карточка доступа обновилась. Проверьте текущие PIN перед повтором.')

    if action == 'disable_legacy':
        if not all(machine_access_queryset(equipment, shift).filter(is_active=True).exists() for shift in ShiftType.values):
            raise ValidationError('Сначала выдайте оба новых PIN.')
        employee = employees.get(machine_actor_key(equipment.pk))
        if employee and EmployeeShift.objects.filter(employee=employee, closed_at__isnull=True).exists():
            raise ValidationError('Сначала закройте смену, открытую по старому PIN.')
        for access in machine_access_queryset(equipment).select_for_update(of=('self',)):
            disable_contractor_pin(access)
        return {}

    if action == 'issue':
        if len(shift_types) > 1 and any(
            machine_access_queryset(equipment, shift).filter(is_active=True).exists()
            for shift in shift_types
        ):
            raise ValidationError('Один из PIN уже выдан. Управляйте доступом каждой смены отдельно.')
        role = Role.objects.get(code=MACHINE_ROLE, is_active=True)
        return {
            shift: _issue_shift_pin(role, equipment, shift, employees.get(shift_actor_key(equipment, shift)))
            for shift in shift_types
        }
    for shift in shift_types:
        employee = employees.get(shift_actor_key(equipment, shift))
        if employee and EmployeeShift.objects.filter(employee=employee, closed_at__isnull=True).exists():
            raise ValidationError('Сначала закройте смену, открытую с этим PIN.')
        for access in machine_access_queryset(equipment, shift).select_for_update(of=('self',)):
            disable_contractor_pin(access)
    return {}


def _start_machine_session(request, access, equipment):
    from .active_role import activate_role_session

    request.session.flush()
    activate_role_session(request, access)
    request.session[MACHINE_SESSION_KEY] = equipment.pk
    request.session.set_expiry(int(timedelta(hours=24).total_seconds()))
    login_succeeded(request, 'machine', access)


def _pin_access_is_active(access):
    return bool(
        access.is_active and access.status == EmployeeAccess.Status.ACTIVATED
        and access.role.is_active and access.employee.is_active and access.employee.status == Employee.Status.ACTIVE
    )


@transaction.atomic
def _authenticate_shift_pin(request, pin):
    if not SHIFT_PIN_PATTERN.fullmatch(pin):
        login_denied(request, 'machine', reason='bad_format')
        return False
    digest = _pin_digest(pin)
    candidates = list(EmployeeAccess.objects.filter(
        _pin_match(digest), role__code=MACHINE_ROLE,
        employee__personnel_number__startswith=MACHINE_ACTOR_PREFIX,
    ).values('pk', 'employee_id')[:2])
    if len(candidates) != 1:
        login_denied(request, 'machine', reason='conflict' if candidates else 'machine')
        return False
    candidate = candidates[0]
    Employee.objects.select_for_update().get(pk=candidate['employee_id'])
    access = EmployeeAccess.objects.select_for_update(of=('self',)).select_related('employee', 'role').get(pk=candidate['pk'])
    actor = SHIFT_ACTOR_PATTERN.fullmatch(access.employee.personnel_number)
    matches_digest = access.access_code == digest or access.access_code.startswith(f'{digest}$')
    if not actor or not matches_digest or not _pin_access_is_active(access):
        login_denied(request, 'machine', reason='machine_off', employee=access.employee)
        return False
    equipment = machine_available_to_actor(int(actor[1]), access.employee)
    if not equipment:
        login_denied(request, 'machine', reason='machine_off', employee=access.employee)
        return False
    _start_machine_session(request, access, equipment)
    return True


def sign_in_by_shift_pin(request, pin):
    return sign_in_by_contractor_pin(request, pin, _authenticate_shift_pin, app='machine')


def sign_in_by_contractor_pin(request, pin, authenticate, *, app):
    address = str(request.META.get('REMOTE_ADDR') or 'unknown')[:128]
    key = 'contractor-pin-failures:' + salted_hmac('contractor-pin-login-ip', address).hexdigest()
    if cache.get(key, 0) >= MAX_LOGIN_FAILURES:
        login_denied(request, app, reason='limit')
        return 'retry'
    if authenticate(request, pin):
        return 'ok'
    if not cache.add(key, 1, timeout=LOGIN_WINDOW_SECONDS):
        try:
            cache.incr(key)
        except ValueError:
            cache.add(key, 1, timeout=LOGIN_WINDOW_SECONDS)
    return 'invalid'


@transaction.atomic
def sign_in_to_legacy_machine(request, equipment, pin):
    candidates = list(machine_access_queryset(equipment).values('pk', 'employee_id')[:2])
    if len(candidates) != 1:
        login_denied(request, 'machine', reason='conflict' if candidates else 'machine_off')
        return 'invalid'
    candidate = candidates[0]
    Employee.objects.select_for_update().get(pk=candidate['employee_id'])
    access = (
        EmployeeAccess.objects.select_for_update(of=('self',))
        .select_related('employee', 'role')
        .get(pk=candidate['pk'])
    )
    if not _pin_access_is_active(access):
        login_denied(request, 'machine', reason='machine_off', employee=access.employee)
        return 'invalid'
    equipment = machine_available_to_actor(equipment.pk, access.employee)
    if not equipment:
        login_denied(request, 'machine', reason='machine_off', employee=access.employee)
        return 'invalid'
    now = timezone.now()
    if access.blocked_at and now < access.blocked_at + timedelta(minutes=10):
        login_denied(request, 'machine', reason='limit', employee=access.employee)
        return 'retry'
    if not PIN_PATTERN.fullmatch(pin) or not check_password(pin, access.access_code):
        # Store the cooldown in the database so parallel workers share one limit.
        failures = int(access.block_reason) if access.block_reason.isdecimal() and not access.blocked_at else 0
        access.block_reason = str(failures + 1)
        access.blocked_at = now if failures >= 4 else None
        access.save(update_fields=['blocked_at', 'block_reason'])
        login_denied(request, 'machine', reason='pin' if PIN_PATTERN.fullmatch(pin) else 'bad_format',
                     employee=access.employee)
        return 'invalid'
    access.blocked_at = None
    access.block_reason = ''
    access.save(update_fields=['blocked_at', 'block_reason'])
    _start_machine_session(request, access, equipment)
    request.session['contractor_excavator_slot'] = machine_slot(equipment)
    return 'ok'

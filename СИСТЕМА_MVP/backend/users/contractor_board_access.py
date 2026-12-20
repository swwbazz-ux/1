"""Один отзывной PIN для просмотра пульта организации на нескольких устройствах."""

import re
from json import dumps

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac

from .app_catalog import _main_site_url
from .auth_journal import login_denied, login_succeeded
from .excavator_machine_access import (
    BOARD_ACTOR_PREFIX, SHIFT_PIN_LENGTH, disable_contractor_pin, issue_contractor_pin,
    lock_machine_pin_changes, matching_contractor_pins, read_contractor_pin, sign_in_by_contractor_pin,
)
from .models import ContractorOrganization, Employee, EmployeeAccess, Role
from .role_apps import CONTRACTOR_DISPATCHER


BOARD_SESSION_KEY = 'contractor_board_pin'
BOARD_PIN_PATTERN = re.compile(rf'[0-9]{{{SHIFT_PIN_LENGTH}}}')
BOARD_PIN_ACTIONS = {
    'issue': 'Выдан PIN пульта подрядчика',
    'reset': 'Сброшен PIN пульта подрядчика',
    'disable': 'Отключён PIN пульта подрядчика',
}


def _key(organization_id):
    return f'{BOARD_ACTOR_PREFIX}{organization_id}'


def _credential(organization_id):
    return EmployeeAccess.objects.select_related('role').filter(
        employee__personnel_number=_key(organization_id), role__code=CONTRACTOR_DISPATCHER,
    ).first()


def _revision(organization_id, access):
    # A reset changes the revision on every browser. Signing in does not.
    state = [organization_id]
    if access:
        state.extend((access.pk, access.access_code, access.status, access.is_active, access.role.is_active))
    return salted_hmac('contractor-board-revision', dumps(state), algorithm='sha256').hexdigest()


def _enabled(access):
    return bool(access and access.is_active and access.status == EmployeeAccess.Status.ACTIVATED)


def board_pin_states(organizations):
    """Версии и разрешённые действия для списка без расшифровки PIN."""
    owners = {_key(org.pk): org for org in organizations}
    accesses = EmployeeAccess.objects.filter(
        employee__personnel_number__in=owners, role__code=CONTRACTOR_DISPATCHER,
    ).select_related('role', 'employee').only(
        'access_code', 'status', 'is_active', 'role__is_active', 'employee__personnel_number',
    )
    by_key = {access.employee.personnel_number: access for access in accesses}
    role_disabled = Role.objects.filter(code=CONTRACTOR_DISPATCHER, is_active=False).exists()
    return {
        org.pk: {
            'available': org.is_valid_on() and not role_disabled,
            'enabled': _enabled(by_key.get(key)),
            'revision': _revision(org.pk, by_key.get(key)),
        }
        for key, org in owners.items()
    }


def board_pin_card(request, organization, error=''):
    access = _credential(organization.pk)
    enabled = _enabled(access)
    available = organization.is_valid_on() and (not access or access.role.is_active)
    return {
        'error': error,
        'available': available,
        'enabled': enabled,
        'pin': read_contractor_pin(access.access_code, _key(organization.pk)) if enabled and available else None,
        'revision': _revision(organization.pk, access),
        'login_url': _main_site_url(request, reverse('contractor_dispatcher_login')),
    }


@transaction.atomic
def change_board_pin(admin, organization, action, expected_revision):
    from .views import log_admin_action

    lock_machine_pin_changes()
    organization = ContractorOrganization.objects.select_for_update().get(pk=organization.pk)
    access = _credential(organization.pk)
    if not constant_time_compare(expected_revision, _revision(organization.pk, access)):
        raise ValidationError('Доступ уже изменён. Проверьте текущий PIN.')
    allowed = ('reset', 'disable') if _enabled(access) else ('issue',)
    if action not in allowed:
        raise ValidationError('Проверьте текущее состояние доступа.')
    if action == 'disable':
        disable_contractor_pin(access)
    else:
        if not organization.is_valid_on():
            raise ValidationError('Проверьте допуск организации и срок действия договора.')
        role, _ = Role.objects.get_or_create(
            code=CONTRACTOR_DISPATCHER, defaults={'name': 'Диспетчер подрядчика'},
        )
        if not role.is_active:
            raise ValidationError('Роль «Диспетчер подрядчика» отключена.')
        if not access:
            # Like machine PINs, use a reserved non-person record. It is never a
            # login identity, has no phone and cannot be selected in personnel.
            actor = Employee.objects.create(
                full_name=f'Пульт подрядчика №{organization.pk}', personnel_number=_key(organization.pk),
                is_active=False, status=Employee.Status.DEACTIVATED,
            )
            access = EmployeeAccess(employee=actor, role=role)
        issue_contractor_pin(access, _key(organization.pk))
    log_admin_action(admin.employee, BOARD_PIN_ACTIONS[action], organization)


def _authenticate(request, pin):
    if not BOARD_PIN_PATTERN.fullmatch(pin):
        login_denied(request, CONTRACTOR_DISPATCHER, reason='bad_format')
        return False
    matches = list(matching_contractor_pins(pin).select_related('role', 'employee').filter(
        role__code=CONTRACTOR_DISPATCHER, role__is_active=True,
        employee__personnel_number__startswith=BOARD_ACTOR_PREFIX,
    )[:2])
    if len(matches) != 1 or not _enabled(matches[0]):
        login_denied(request, CONTRACTOR_DISPATCHER, reason='pin')
        return False
    access = matches[0]
    key = access.employee.personnel_number
    suffix = key.removeprefix(BOARD_ACTOR_PREFIX)
    if not re.fullmatch(r'[1-9][0-9]{0,18}', suffix) or read_contractor_pin(access.access_code, key) != pin:
        login_denied(request, CONTRACTOR_DISPATCHER, reason='pin')
        return False
    org = ContractorOrganization.objects.filter(pk=int(suffix)).first()
    if not org or not org.is_valid_on():
        login_denied(request, CONTRACTOR_DISPATCHER, reason='expired', employee=access.employee)
        return False
    request.session.flush()
    request.session[BOARD_SESSION_KEY] = [org.pk, _revision(org.pk, access)]
    request.session.set_expiry(24 * 60 * 60)
    login_succeeded(request, CONTRACTOR_DISPATCHER, access)
    return True


def sign_in_by_board_pin(request, pin):
    return sign_in_by_contractor_pin(request, pin, _authenticate, app=CONTRACTOR_DISPATCHER)


def board_session(request):
    """Check current contract and PIN on the initial page and every refresh."""
    session = request.session.get(BOARD_SESSION_KEY)
    if not session or request.session.get('employee_access_id') or getattr(request, 'observer_mode', False):
        return None
    org_id, revision = session
    access = _credential(org_id)
    if not _enabled(access) or not access.role.is_active or not constant_time_compare(revision, _revision(org_id, access)):
        return None
    organization = ContractorOrganization.objects.filter(pk=org_id).first()
    if not organization or not organization.is_valid_on():
        return None
    return organization, revision

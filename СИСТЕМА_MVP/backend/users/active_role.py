from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from shifts.models import EmployeeShift

from .excavator_machine_access import is_machine_actor, machine_for_session
from .models import Employee, EmployeeAccess
from .role_apps import CONTRACTOR_DISPATCHER


ACTIVE_ROLE_SESSION_KEY = 'active_role_access_id'
ACTIVE_ROLE_GENERATION_SESSION_KEY = 'active_role_login_at'
ACTIVE_ROLE_CODE_SESSION_KEY = 'active_role_code'

SAFE_ROLE_SWITCH_METHODS = {'GET', 'HEAD', 'OPTIONS', 'TRACE'}


def active_access_queryset(employee):
    eligible_employee_ids = Employee.objects.filter(
        Employee.work_eligibility_q()
    ).values('pk')
    return (
        EmployeeAccess.objects
        .filter(
            employee=employee,
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
            role__is_active=True,
            employee__is_active=True,
            employee__status=Employee.Status.ACTIVE,
        )
        .filter(employee_id__in=eligible_employee_ids)
        .select_related('employee', 'role', 'employee__contractor_organization')
    )


def active_access_for_employee_role(employee, role_code):
    """Return the employee's unambiguous activated access for one workplace."""
    accesses = list(
        active_access_queryset(employee)
        .filter(role__code=role_code)
        .order_by('id')[:2]
    )
    return accesses[0] if len(accesses) == 1 else None


def latest_active_role_access(employee):
    return (
        active_access_queryset(employee)
        .exclude(last_login_at__isnull=True)
        .order_by('-last_login_at', '-id')
        .first()
    )


def role_session_state(request, access=None):
    if access is None:
        access_id = request.session.get('employee_access_id')
        if not access_id:
            return {
                'authenticated': False,
                'is_active': True,
                'access': None,
                'active_access': None,
            }
        access = (
            EmployeeAccess.objects
            .select_related('employee', 'role', 'employee__contractor_organization')
            .filter(id=access_id)
            .first()
        )
    if not access:
        return {
            'authenticated': False,
            'is_active': False,
            'access': None,
            'active_access': None,
        }
    if (
        access.role.code == CONTRACTOR_DISPATCHER
        or not access.is_active
        or access.status != EmployeeAccess.Status.ACTIVATED
        or not access.role.is_active
        or not access.employee.is_active
        or access.employee.status != Employee.Status.ACTIVE
        or not access.employee.contractor_access_is_valid()
        or (
            is_machine_actor(access.employee)
            and (
                not request.session.get(ACTIVE_ROLE_GENERATION_SESSION_KEY)
                or not machine_for_session(request, access)
            )
        )
    ):
        return {
            'authenticated': False,
            'is_active': False,
            'access': access,
            'active_access': None,
            'active_role_code': '',
            'active_role_changed_at': None,
        }

    observer_access = getattr(request, 'observer_access', None)
    if getattr(request, 'observer_mode', False) and observer_access and observer_access.pk == access.pk:
        return {
            'authenticated': True,
            'is_active': True,
            'access': access,
            'active_access': access,
            'active_role_code': access.role.code,
            'active_role_changed_at': access.last_login_at,
            'session_role_code': access.role.code,
            'session_revision': (
                access.last_login_at.isoformat()
                if access.last_login_at
                else ''
            ),
            'observer_mode': True,
        }

    # Role applications have isolated sessions. A login to another role must not
    # turn an already open workplace into read-only mode. The generation still
    # invalidates an older session of this same access.
    active_access = access
    is_active = True
    session_generation = request.session.get(ACTIVE_ROLE_GENERATION_SESSION_KEY)
    session_role_code = request.session.get(ACTIVE_ROLE_CODE_SESSION_KEY, '')
    if access.last_login_at and session_generation:
        parsed_generation = parse_datetime(str(session_generation))
        is_active = bool(
            parsed_generation
            and parsed_generation == access.last_login_at
        )
    if is_active and session_role_code:
        is_active = session_role_code == access.role.code
    return {
        'authenticated': True,
        'is_active': is_active,
        'access': access,
        'active_access': active_access,
        'active_role_code': active_access.role.code if active_access else access.role.code,
        'active_role_changed_at': access.last_login_at,
        'session_role_code': session_role_code or access.role.code,
        'session_revision': str(session_generation or ''),
    }


def _shift_workplace_code(shift):
    if shift.workplace_code:
        return shift.workplace_code
    equipment_type_name = (
        getattr(getattr(shift.equipment, 'equipment_type', None), 'name', '') or ''
    ).lower()
    if 'самосвал' in equipment_type_name:
        return 'driver'
    if 'экскаватор' in equipment_type_name:
        return 'excavator_operator'
    return ''


def _missing_end_readings(shift, workplace_code):
    if not shift.equipment_id:
        return []
    if workplace_code == 'driver':
        required_fields = ('end_fuel', 'end_mileage', 'end_engine_hours')
    elif workplace_code == 'excavator_operator':
        required_fields = ('end_fuel', 'end_engine_hours')
    else:
        required_fields = ()
    return [field for field in required_fields if getattr(shift, field) is None]


def _role_switch_blockers(employee, current_access, shifts):
    from downtimes.models import DowntimeEvent
    from trips.models import OPEN_TRIP_STATUSES, Trip

    blockers = []
    for shift in shifts:
        workplace_code = _shift_workplace_code(shift)
        if not workplace_code:
            blockers.append('есть открытая смена неопределенного legacy-контура')
            continue
        if workplace_code != current_access.role.code:
            blockers.append(
                f'есть открытая смена в другом рабочем контуре: {workplace_code}'
            )
            continue
        if not shift.equipment_id:
            continue
        open_trip_exists = Trip.objects.filter(status__in=OPEN_TRIP_STATUSES).filter(
            Q(truck_id=shift.equipment_id)
            | Q(excavator_id=shift.equipment_id)
            | Q(loading_shift=shift)
            | Q(unloading_shift=shift)
        ).exists()
        if open_trip_exists:
            blockers.append('есть открытый рейс')
        if DowntimeEvent.objects.filter(
            equipment_id=shift.equipment_id,
            ended_at__isnull=True,
        ).exists():
            blockers.append('есть открытый простой')
        if _missing_end_readings(shift, workplace_code):
            blockers.append('не заполнены обязательные конечные показания')
    return list(dict.fromkeys(blockers))


def _close_previous_role_shifts(employee, current_access, shifts):
    from trips.models import OPEN_TRIP_STATUSES, Trip

    now = timezone.now()
    closed = []
    for shift in shifts:
        if _shift_workplace_code(shift) != current_access.role.code:
            continue
        shift.closed_at = now
        shift.closed_by = employee
        closed.append(shift)
        if shift.equipment_id:
            Trip.objects.filter(
                Q(truck_id=shift.equipment_id) | Q(loading_shift=shift),
                status__in=OPEN_TRIP_STATUSES,
            ).update(is_carryover=True)
    if closed:
        EmployeeShift.objects.bulk_update(closed, ['closed_at', 'closed_by'])
        from trips.free_bucket import cancel_free_bucket_acceptances_for_shift
        for shift in closed:
            cancel_free_bucket_acceptances_for_shift(shift, cancelled_at=now)
        from reports.driver_shift_passport_snapshots import (
            enqueue_driver_shift_passport_capture,
        )
        from reports.models import DriverShiftPassportTrigger

        for shift in closed:
            if _shift_workplace_code(shift) != 'driver':
                continue
            enqueue_driver_shift_passport_capture(
                shift=shift,
                trigger=DriverShiftPassportTrigger.ROLE_SWITCH,
                captured_by=employee,
            )
    return closed


def _next_role_timestamp(accesses):
    now = timezone.now()
    latest = max(
        (access.last_login_at for access in accesses if access.last_login_at),
        default=None,
    )
    if latest and now <= latest:
        return latest + timedelta(microseconds=1)
    return now


@transaction.atomic
def activate_role_session(request, access):
    employee = (
        Employee.objects
        .select_for_update()
        .get(pk=access.employee_id)
    )
    accesses = list(
        active_access_queryset(employee)
        .select_for_update(of=('self',))
        .order_by('id')
    )
    target_access = next((item for item in accesses if item.id == access.id), None)
    if target_access is None:
        raise ValidationError('Активированный доступ сотрудника не найден.')
    if target_access.role.code == CONTRACTOR_DISPATCHER:
        raise ValidationError('Для пульта подрядчика требуется PIN организации.')

    activated_at = _next_role_timestamp(accesses)
    target_access.last_login_at = activated_at
    target_access.save(update_fields=['last_login_at'])

    from core.models import bump_operational_state

    bump_operational_state(
        'EmployeeAccess:active_role_changed',
        event_type='active_role_changed',
        object_type='EmployeeAccess',
        object_id=target_access.id,
        payload={
            'employee_id': employee.id,
            'active_access_id': target_access.id,
            'active_role_code': target_access.role.code,
        },
    )

    request.session['employee_access_id'] = target_access.id
    request.session[ACTIVE_ROLE_SESSION_KEY] = target_access.id
    request.session[ACTIVE_ROLE_GENERATION_SESSION_KEY] = activated_at.isoformat()
    request.session[ACTIVE_ROLE_CODE_SESSION_KEY] = target_access.role.code
    return target_access

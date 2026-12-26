"""Personal application grants. Role access remains authoritative for workplaces."""
from collections import defaultdict

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .access_auth import find_unactivated_accesses_by_phone
from .app_catalog import android_install_url, crew_install_url, employee_login_url
from .forms import is_valid_russian_mobile_phone
from . import mechanic_invite
from .models import AdminActionLog, Employee, EmployeeAccess, EmployeeApplicationSettings, Role
from .role_apps import ROLE_APPS
from .work_profiles import PRODUCTION_APP_ROLE_CODES, app_role_matches_profile


CREW = 'crew_viewer'
PERSONAL = 'employee_portal'
# Administrative privileges and organisation PINs are not ordinary staff grants.
WORKPLACES = {app.role_code: app for app in ROLE_APPS if app.role_code != 'admin'}
LABELS = {
    CREW: 'Расстановка · просмотр',
    **{code: app.name for code, app in WORKPLACES.items()},
    'deputy_mining_manager': 'Зам. начальника · управление расстановкой',
    'dispatcher': 'Горный диспетчер · пульт',
    'oup': 'Отдел управления персоналом',
    PERSONAL: 'Сотрудник',
}
STATUS = EmployeeAccess.Status
SALT = 'users.employee-application-selection.v1'


def can_view_crew(employee):
    return not EmployeeApplicationSettings.objects.filter(employee=employee, crew_allowed=False).exists()


def managed_selection(employee):
    return EmployeeApplicationSettings.objects.filter(employee=employee).first()


def _usable(item):
    return (item.is_active and item.role.is_active and item.status in {STATUS.ACTIVATED, STATUS.NOT_ACTIVATED}
            and not item.blocked_at and not item.deactivated_at)


def _personal_link(request, view):
    path = reverse(view)
    host = request.get_host().split(':')[0]
    if host in {'localhost', '127.0.0.1'}:
        return request.build_absolute_uri(path)
    if host.endswith('.localhost'):
        return f'http://localhost:{request.get_port()}{path}'
    return f'https://driverform.ru{path}'


def _pending_key(item):
    return [item.role.code, item.primary_code_issued_at.isoformat() if item.primary_code_issued_at else None]


def first_pending_access(pending):
    """Prefer the approved personal sign-in over alphabetic role order."""
    if len(pending) > 1 and len({item.employee_id for item in pending}) == 1:
        policy = managed_selection(pending[0].employee)
        if policy and policy.activation_group:
            group = [item for item in pending if policy.activation_group.get(str(item.pk)) == _pending_key(item)]
            if group:
                return min(group, key=lambda a: (a.role.code != PERSONAL, a.pk))
    return pending[0]


def _snapshot(employee, items, settings):
    return [
        employee.pk, employee.status, employee.is_active, employee.is_protected,
        salted_hmac(SALT, employee.phone or '', algorithm='sha256').hexdigest(),
        employee.personnel_position_id, employee.personnel_department_id,
        settings.crew_allowed if settings else None,
        sorted([a.pk, _pending_key(a), a.mechanic_office, a.status, a.is_active, a.role.is_active, bool(a.blocked_at),
                bool(a.deactivated_at)] for a in items),
    ]


def _options(employee, items, crew):
    by_code = defaultdict(list)
    for item in items:
        by_code[item.role.code].append(item)
    roles = {role.code: role for role in Role.objects.filter(is_active=True, code__in=WORKPLACES)}
    admin = any(_usable(item) for item in by_code['admin'])
    result = [dict(code=CREW, label=LABELS[CREW], selected=crew, locked='', role=None)]
    for code, role in sorted(roles.items(), key=lambda pair: LABELS[pair[0]]):
        records = by_code[code]
        selected = any(_usable(item) for item in records)
        locked = ''
        if admin and code in {'settlement_clerk', 'oup'}:
            selected = True
            locked = 'По роли администратора'
        elif len(records) > 1:
            locked = 'Несколько записей одной роли'
        elif any(item.status == STATUS.BLOCKED or item.blocked_at for item in records):
            locked = 'Заблокировано'
        elif (not selected and code in PRODUCTION_APP_ROLE_CODES and employee.personnel_position_id
              and not app_role_matches_profile(employee, code, allow_pending_access=True)):
            locked = 'Требуется специализация'
        result.append(dict(code=code, label=LABELS[code], selected=selected, locked=locked, role=role,
                           suggested=code == 'mechanic' and mechanic_invite.has_mechanic_position(employee),
                           senior=code == 'mechanic' and selected and any(a.mechanic_office for a in records)))
    return result


def application_panel(request, employee, items, actor):
    settings = managed_selection(employee)
    options = _options(employee, items, settings.crew_allowed if settings else True)
    enabled = (employee.is_active and employee.status in {Employee.Status.ACTIVE, Employee.Status.NOT_ACTIVATED}
               and employee.contractor_access_is_valid())
    editable = enabled and (not employee.is_protected or employee.pk == actor.employee_id)
    mechanic = next((o for o in options if o['code'] == 'mechanic'), None)
    invite = None
    if (mechanic and mechanic['selected'] and not mechanic['locked'] and enabled
            and not employee.is_protected and actor.role.code == 'admin' and not getattr(request, 'observer_mode', False)):
        item = next(a for a in items if a.role.code == 'mechanic' and _usable(a))
        invite = mechanic_invite.invitation(employee, item)
    links = []
    if enabled and any(_usable(item) and app_role_matches_profile(employee, item.role.code, allow_pending_access=True)
                       for item in items):
        for option in options:
            code = option['code']
            if not option['selected'] or not app_role_matches_profile(employee, code, allow_pending_access=True):
                continue
            if code == CREW:
                url = crew_install_url(request)
            elif code == 'mechanic':
                # The dedicated invitation includes both destinations where appropriate.
                if not invite or invite.get('problem'):
                    continue
                url = mechanic_invite.INSTALL
            else:
                url = android_install_url(request, code) or employee_login_url(request, code)
            links.append({'code': code, 'label': option['label'], 'url': url})
        if len(links) > 1:
            links.insert(0, {'code': 'choose', 'label': 'Мои приложения', 'url': _personal_link(request, 'app_choose')})
    return {
        'editable': editable, 'options': options, 'links': links, 'mechanic_invite': invite,
        'other_links': [link for link in links if link['code'] != 'mechanic'],
        'has_other_apps': any(o['code'] != CREW and not o['selected'] and not o['suggested'] for o in options),
        'selected_count': sum(o['selected'] for o in options),
        'revision': signing.dumps(_snapshot(employee, items, settings), salt=SALT, compress=True),
    }


def _permanent_pin(items):
    return next((a.access_code for a in items if _usable(a) and a.status == STATUS.ACTIVATED
                 and len(a.access_code) == 6 and a.access_code.isdigit()), '')


def _grant(employee, role, previous, pin, now):
    from .live_monitor import force_end_access_sessions

    access = previous or EmployeeAccess(employee=employee, role=role)
    if previous:
        force_end_access_sessions(access=previous)
    access.is_active = True
    access.status = STATUS.ACTIVATED if pin else STATUS.NOT_ACTIVATED
    access.access_code = pin
    access.activated_at = now if pin else None
    access.deactivated_at = None
    access.primary_code_issued_at = None
    access.save()
    if not app_role_matches_profile(employee, role.code, allow_pending_access=True):
        raise ValidationError(f'Проверьте специализацию для приложения «{LABELS[role.code]}».')
    return access


def _revoke(employee, access, actor, now):
    from assignments.services import clear_active_equipment_assignment
    from .live_monitor import force_end_access_sessions

    access.status = STATUS.DEACTIVATED
    access.is_active = False
    access.deactivated_at = now
    access.save(update_fields=['status', 'is_active', 'deactivated_at'])
    force_end_access_sessions(access=access)
    clear_active_equipment_assignment(employee=employee, assigned_by=actor, role_code=access.role.code)


@transaction.atomic
def update_applications(employee_id, actor, submitted, revision, *, mechanic_level=None):
    from shifts.models import EmployeeShift
    from .excavator_machine_access import personnel_only
    from .protected_cards import raise_protected

    employee = personnel_only(Employee.objects.select_for_update()).get(pk=employee_id)
    if employee.is_protected and employee.pk != actor.employee_id:
        raise_protected()
    if (not employee.is_active or employee.status not in {Employee.Status.ACTIVE, Employee.Status.NOT_ACTIVATED}
            or not employee.contractor_access_is_valid()):
        raise ValidationError('Сначала восстановите действующий статус сотрудника.')
    items = list(employee.accesses.select_for_update(of=('self',)).select_related('role').order_by('pk'))
    settings = EmployeeApplicationSettings.objects.select_for_update().filter(employee=employee).first()
    try:
        version = signing.loads(revision, salt=SALT)
    except signing.BadSignature:
        version = None
    if version != _snapshot(employee, items, settings):
        raise ValidationError('Доступы изменились. Проверьте обновлённый список и повторите выбор.')
    options = _options(employee, items, settings.crew_allowed if settings else True)
    changes = {o['code']: o for o in options if not o['locked']}
    chosen = set(submitted)
    if not chosen.issubset(changes):
        raise ValidationError('Приложение недоступно для назначения. Проверьте блокировки и специализацию.')
    current = {code for code, option in changes.items() if option['selected']}
    add = chosen - current - {CREW}
    remove = current - chosen - {CREW}
    old_office = any(a.role.code == 'mechanic' and _usable(a) and a.mechanic_office for a in items)
    office = old_office
    if mechanic_level is not None:
        if 'mechanic' not in chosen or mechanic_level not in {'field', 'senior'}:
            raise ValidationError('Выберите один вариант доступа к «Механику».')
        office = mechanic_level == 'senior'
        if (office and not old_office) or 'mechanic' in add:
            mechanic_invite.check_level(employee, actor, mechanic_level)
    if (add or remove) and EmployeeShift.objects.filter(employee=employee, closed_at__isnull=True).exists():
        raise ValidationError('Сначала закройте текущую смену сотрудника. Выбор приложений не изменён.')

    # Keep a personal sign-in for a viewer with no workplace. Never turn
    # a blocked or suspended account into a new login by ticking a box.
    available = [a for a in items if _usable(a) and a.role.code not in remove]
    needs_personal = CREW in chosen and not available and not add
    if needs_personal and any(a.role.code == PERSONAL or a.status == STATUS.BLOCKED for a in items):
        raise ValidationError('Проверьте заблокированный или отключённый личный доступ сотрудника.')
    if needs_personal:
        base_role = Role.objects.filter(code=PERSONAL, is_active=True).first()
        if not base_role:
            raise ValidationError('Не найдена действующая роль «Сотрудник».')
        changes[PERSONAL] = {'role': base_role}
        add.add(PERSONAL)
    if add and not is_valid_russian_mobile_phone(employee.phone or ''):
        raise ValidationError('Сначала укажите корректный номер телефона в карточке сотрудника.')
    if add and any(a.employee_id != employee.pk for a in find_unactivated_accesses_by_phone(employee.phone)):
        raise ValidationError('Этот номер указан ещё в одной карточке. Проверьте номер сотрудника.')
    if add and any(a.status == STATUS.BLOCKED or a.blocked_at for a in items) and not any(map(_usable, items)):
        raise ValidationError('Сначала проверьте блокировку сотрудника.')

    pin = _permanent_pin(items)
    if add and not pin and any(_usable(a) and a.status == STATUS.ACTIVATED for a in items):
        raise ValidationError('Сначала проверьте постоянный PIN сотрудника.')
    now = timezone.now()
    existing = {a.role.code: a for a in items}
    for code in sorted(remove):
        _revoke(employee, existing[code], actor.employee, now)
    for code in sorted(add):
        access = _grant(employee, changes[code]['role'], existing.get(code), pin, now)
        if code not in existing:
            items.append(access)

    if 'mechanic' in chosen and office != old_office:
        mechanic = next(a for a in items if a.role.code == 'mechanic')
        mechanic.mechanic_office = office
        mechanic.save(update_fields=['mechanic_office'])

    policy = settings or EmployeeApplicationSettings(employee=employee)
    policy.crew_allowed = CREW in chosen
    # Bind first activation to only the approved, still-pending rows. A
    # later role change, PIN reset or block must never join this group.
    candidates = [a for a in items if _usable(a) and a.status == STATUS.NOT_ACTIVATED
                  and (a.role.code in chosen or a.role.code == PERSONAL)]
    policy.activation_group = {str(a.pk): _pending_key(a) for a in candidates} if len(candidates) > 1 else {}
    policy.save()
    AdminActionLog.objects.create(
        actor=actor.employee, action='Изменены разрешённые приложения сотрудника',
        action_code='employee_applications_updated', object_type='Employee', object_id=str(employee.pk),
        object_repr=str(employee), old_value=', '.join(
            mechanic_invite.SENIOR if c == 'mechanic' and old_office else LABELS[c] for c in sorted(current)),
        new_value=', '.join(
            mechanic_invite.SENIOR if c == 'mechanic' and office else LABELS[c] for c in sorted(chosen)),
    )


def activate_granted_apps(access):
    """Called under the employee lock after a successful first PIN creation."""
    policy = EmployeeApplicationSettings.objects.select_for_update().filter(employee_id=access.employee_id).first()
    if not policy or policy.activation_group.get(str(access.pk)) != _pending_key(access):
        return
    siblings = EmployeeAccess.objects.select_for_update(of=('self',)).select_related('role').filter(
        employee_id=access.employee_id, pk__in=policy.activation_group.keys(),
        status=STATUS.NOT_ACTIVATED, is_active=True, role__is_active=True,
    )
    for item in siblings:
        if (not _usable(item) or policy.activation_group.get(str(item.pk)) != _pending_key(item)
                or item.role.code not in {*WORKPLACES, PERSONAL}
                or not app_role_matches_profile(access.employee, item.role.code, allow_pending_access=True)):
            continue
        item.status = STATUS.ACTIVATED
        item.activated_at = access.activated_at
        item.access_code = access.access_code
        item.save(update_fields=['access_code', 'status', 'activated_at'])
    policy.activation_group = {}
    policy.save(update_fields=['activation_group'])

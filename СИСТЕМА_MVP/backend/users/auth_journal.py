"""Audit final login decisions, never the entered credentials or raw request."""
import logging

from django.db import transaction

from .forms import is_valid_russian_mobile_phone, normalize_phone
from .models import AdminActionLog, Employee, EmployeeAccess
from .role_apps import CONTRACTOR_DISPATCHER, ROLE_APPS

logger = logging.getLogger(__name__)

SUCCESS = 'auth_success'
DENIED = 'auth_denied'
AUTH_CODES = (SUCCESS, DENIED)
APPS = {
    'common': 'Общий вход',
    **{app.role_code: app.name for app in ROLE_APPS},
    'master_tablet': 'Планшет горного мастера',
    'machine': 'Экскаватор подрядчика',
    CONTRACTOR_DISPATCHER: 'Диспетчер подрядчика',
    'portal': 'Корпоративный портал',
}
STAGES = {
    'phone': 'Проверка номера',
    'pin': 'Вход по PIN',
    'activation': 'Первый вход',
    'shift': 'Подтверждение перед сменой',
}
REASONS = {
    'ok': 'Вход выполнен',
    'verified': 'Доступ подтверждён',
    'bad_phone': 'Неверный формат номера',
    'unknown': 'Номер не найден',
    'conflict': 'Несколько подходящих записей',
    'inactive': 'Карточка сотрудника неактивна',
    'expired': 'Доступ подрядчика недействителен',
    'wrong_app': 'Нет доступа к этому приложению',
    'portal_scope': 'Сотрудник недоступен на этом портале',
    'profile': 'Роль не соответствует рабочему профилю',
    'blocked': 'Доступ заблокирован',
    'disabled': 'Доступ отключён',
    'pending': 'Доступ не активирован',
    'bad_format': 'Неверный формат PIN',
    'pin': 'PIN не совпал для этого приложения',
    'activation': 'Новый PIN не прошёл проверку',
    'changed': 'Доступ изменился во время входа',
    'expired_session': 'Первый вход прерван. Номер нужно подтвердить заново',
    'session': 'Не удалось открыть сессию',
    'limit': 'Временное ограничение после повторных попыток',
    'machine': 'Сменный PIN не найден',
    'machine_off': 'Техника недоступна',
    'consent': 'Не подтверждено согласие',
}


def admin_actions():
    """Keep attempts out of the admin activity feed, totals and workbook."""
    return AdminActionLog.objects.exclude(action_code__in=AUTH_CODES)


def _device(request):
    ua = request.META.get('HTTP_USER_AGENT', '').lower()
    platform = next((name for token, name in (
        ('android', 'Android'), ('iphone', 'iPhone'), ('ipad', 'iPad'),
        ('windows', 'Windows'), ('macintosh', 'macOS'), ('linux', 'Linux'),
    ) if token in ua), '')
    browser = next((name for token, name in (
        ('; wv)', 'WebView'), ('edg/', 'Edge'), ('yabrowser/', 'Яндекс'),
        ('opr/', 'Opera'), ('firefox/', 'Firefox'), ('fxios/', 'Firefox'),
        ('chrome/', 'Chrome'), ('crios/', 'Chrome'), ('safari/', 'Safari'),
    ) if token in ua), '')
    return ' · '.join(filter(None, (platform, browser))) or 'Не определено'


def _employee_for_phone(phone):
    if not is_valid_russian_mobile_phone(phone):
        return None, 'bad_phone'
    # Same 7/8 and formatting rules as normalize_phone. Include disabled cards.
    digits = normalize_phone(phone)
    pattern = r'^\D*[78]\D*' + r'\D*'.join(digits[1:]) + r'\D*$'
    matches = list(Employee.objects.filter(phone__regex=pattern)
                   .select_related('contractor_organization').order_by('pk')[:2])
    if len(matches) != 1:
        return None, 'conflict' if matches else 'unknown'
    return matches[0], None


def _access_reason(employee, roles, stage, valid_format, app):
    if not employee.is_active or employee.status not in (
        Employee.Status.ACTIVE, Employee.Status.NOT_ACTIVATED,
    ):
        return 'inactive'
    if not employee.contractor_access_is_valid():
        return 'expired'
    accesses = EmployeeAccess.objects.filter(employee=employee)
    if roles:
        accesses = accesses.filter(role__code__in=roles)
    states = list(accesses.values_list('status', 'is_active', 'role__is_active', 'blocked_at', 'deactivated_at'))
    if not states:
        return 'wrong_app'
    eligible = []
    blocked = False
    for status, enabled, role_active, blocked_at, deactivated_at in states:
        # The timekeeper's dedicated login also checks these two timestamps.
        if status == EmployeeAccess.Status.BLOCKED or (app == 'timekeeper' and blocked_at):
            blocked = True
        elif enabled and role_active and not (app == 'timekeeper' and deactivated_at):
            eligible.append(status)
    active = eligible.count(EmployeeAccess.Status.ACTIVATED)
    if not active:
        if blocked:
            return 'blocked'
        return 'pending' if EmployeeAccess.Status.NOT_ACTIVATED in eligible else 'disabled'
    if len(roles) == 1 and active > 1:
        return 'conflict'
    if employee.status == Employee.Status.NOT_ACTIVATED and app in ('portal', 'timekeeper', 'master_tablet'):
        return 'pending'
    if stage == 'phone':
        return 'profile'
    if not valid_format:
        return 'bad_format'
    return 'pin'


def _record(request, app, *, stage, reason, employee=None, phone='', roles=(), valid_format=True):
    # A savepoint isolates journal failures from any enclosing shift transaction.
    # No exception text, user-provided reason, raw phone, PIN or session identifiers.
    try:
        with transaction.atomic():
            if employee is None and (phone or reason is None):
                employee, issue = _employee_for_phone(phone)
                reason = reason or issue
            if reason is None:
                if not roles and app in APPS and app not in ('common', 'portal'):
                    roles = ('mining_master' if app == 'master_tablet' else app,)
                reason = _access_reason(employee, roles, stage, valid_format, app)
            accepted = reason in ('ok', 'verified')
            label = employee.full_name if employee else ''
            if app == 'machine' and label:
                label = f'Экскаватор № {label}'
            if not label and is_valid_russian_mobile_phone(phone):
                label = '••• ' + normalize_phone(phone)[-4:]
            AdminActionLog.objects.create(
                action_code=SUCCESS if accepted else DENIED,
                action=REASONS[reason],
                actor=employee if accepted else None,
                object_type=app if app in APPS else 'common',
                object_id=str(employee.pk) if employee else '',
                object_repr=label[:255],
                new_value=stage,
                comment=_device(request),
            )
    except Exception:
        logger.error('Не удалось записать событие журнала авторизации.')


def login_succeeded(request, app, access, *, stage='pin'):
    _record(request, app, employee=access.employee, stage=stage,
            reason='verified' if stage == 'shift' else 'ok')


def login_denied(request, app, *, phone='', stage='pin', roles=(), reason=None,
                 employee=None, valid_format=True):
    _record(request, app, employee=employee, phone=phone, roles=roles, stage=stage,
            reason=reason, valid_format=valid_format)

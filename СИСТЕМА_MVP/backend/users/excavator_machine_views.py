from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from shifts.models import ShiftType

from .app_catalog import android_apk_for_role
from .auth_journal import login_denied
from .excavator_machine_access import (
    MACHINE_ROLE,
    SHIFT_PIN_LENGTH,
    SHIFT_PIN_PATTERN,
    OLD_SHIFT_PIN_LENGTH,
    change_machine_pins,
    eligible_machine_queryset,
    machine_access_queryset,
    machine_for_slot,
    machine_is_eligible,
    machine_pin_revision,
    shift_pin_state,
    sign_in_by_shift_pin,
    sign_in_to_legacy_machine,
)
from .models import Role
from .role_apps import get_role_app, get_role_app_for_request


@never_cache
@require_http_methods(['GET', 'POST'])
def machine_excavator_login(request, slot=None):
    role_app = get_role_app_for_request(request)
    if role_app and role_app.role_code != MACHINE_ROLE:
        raise Http404
    equipment = machine_for_slot(slot) if slot else None
    if slot and (
        not equipment or not machine_access_queryset(equipment).filter(is_active=True).exists()
    ):
        if request.method == 'POST':
            login_denied(request, 'machine', reason='machine_off')
        return redirect('machine_excavator_login')
    error = ''
    status = 200
    pin_length = 8 if equipment else SHIFT_PIN_LENGTH
    if request.method == 'POST':
        pin = request.POST.get('pin', '').strip()
        result = (
            sign_in_to_legacy_machine(request, equipment, pin) if equipment else sign_in_by_shift_pin(request, pin)
        )
        if result == 'ok':
            return redirect('excavator_work')
        if result == 'retry':
            error = 'Слишком много попыток. Попробуйте снова через несколько минут.'
            status = 429
        else:
            error = 'PIN не подошёл или доступ отключён.'
            status = 400
    return render(request, 'users/excavator_machine_login.html', {
        'equipment': equipment,
        'contractor_apk': android_apk_for_role(MACHINE_ROLE),
        'pin_length': pin_length,
        'pin_pattern': r'[0-9]{8}' if equipment else SHIFT_PIN_PATTERN.pattern,
        'pin_max_length': pin_length if equipment else OLD_SHIFT_PIN_LENGTH,
        'pin_placeholder': '•' * pin_length,
        'error': error,
        'login_role_app': get_role_app(MACHINE_ROLE),
        'combined_mobile_login': True,
        'login_step': 'pin',
    }, status=status)


@never_cache
@require_http_methods(['GET', 'POST'])
def machine_excavator_manage(request, equipment_id):
    from .active_role import role_session_state
    from .views import require_admin_access, system_admin_reference_detail_view

    access = require_admin_access(request)
    if not access or not role_session_state(request, access)['is_active']:
        raise Http404
    equipment = eligible_machine_queryset().filter(pk=equipment_id).first()
    if not equipment or not machine_is_eligible(equipment):
        raise Http404
    if request.method == 'POST':
        return system_admin_reference_detail_view(
            request, 'equipment', legacy_machine_pin_id=equipment_id,
        )
    url = reverse('system_admin_reference_detail', args=['equipment'])
    return redirect(f'{url}?edit={equipment_id}&pin=1#contractor-machine-pin')


def apply_machine_pin_action(access, equipment, action, expected_revision):
    from .views import log_admin_action

    operation, _, shift = action.partition(':')
    if action == 'disable_legacy':
        shift_types = ()
    elif operation == 'issue' and shift == 'both':
        shift_types = tuple(ShiftType.values)
    elif operation in {'issue', 'disable'} and shift in ShiftType.values:
        shift_types = (shift,)
    else:
        raise Http404
    try:
        pins = change_machine_pins(
            equipment, action=operation, shift_types=shift_types, expected_revision=expected_revision,
        )
    except ValidationError as validation:
        return {}, ' '.join(validation.messages)
    except Role.DoesNotExist:
        return {}, 'Проверьте, что роль Экскаваторщика активна.'
    log_admin_action(
        access.employee,
        'Выдан PIN смены подрядной машины' if pins else 'Отключён PIN подрядной машины',
        equipment,
        comment=', '.join(ShiftType(shift).label for shift in shift_types) or 'Старый вход по ссылке машины',
    )
    return pins, ''


def machine_pin_card_context(request, equipment, error):
    login_path = reverse('machine_excavator_login')
    revision = machine_pin_revision(equipment)
    pin_rows = []
    for shift in ShiftType.values:
        enabled, pin = shift_pin_state(equipment, shift)
        pin_rows.append({
            'shift': shift,
            'label': 'Дневная смена' if shift == ShiftType.DAY else 'Ночная смена',
            'enabled': enabled,
            'pin': pin,
        })
    return {
        'pin_rows': pin_rows,
        'revision': revision,
        'no_pins_enabled': not any(row['enabled'] for row in pin_rows),
        'legacy_enabled': machine_access_queryset(equipment).filter(is_active=True).exists(),
        'error': error,
        'login_url': (
            'https://excavator.driverform.ru' + login_path
            if request.get_host().split(':')[0].endswith('driverform.ru')
            else request.build_absolute_uri(login_path)
        ),
    }

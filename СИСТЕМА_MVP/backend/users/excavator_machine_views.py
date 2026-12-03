from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .excavator_machine_access import (
    MACHINE_ROLE,
    eligible_machine_queryset,
    machine_access_queryset,
    machine_for_slot,
    machine_slot,
    set_machine_access,
    sign_in_to_machine,
)
from .models import Role
from .role_apps import get_role_app, get_role_app_for_request


@never_cache
@require_http_methods(['GET', 'POST'])
def machine_excavator_login(request, slot):
    role_app = get_role_app_for_request(request)
    if role_app and role_app.role_code != MACHINE_ROLE:
        raise Http404
    equipment = machine_for_slot(slot)
    if not equipment:
        raise Http404
    error = ''
    status = 200
    if request.method == 'POST':
        result = sign_in_to_machine(request, equipment, request.POST.get('pin', '').strip())
        if result == 'ok':
            return redirect('excavator_work')
        if result == 'retry':
            error = 'Слишком много попыток. Попробуйте снова через несколько минут.'
            status = 429
        else:
            error = 'PIN не подошёл или доступ к машине отключён.'
            status = 400
    return render(request, 'users/excavator_machine_login.html', {
        'equipment': equipment,
        'error': error,
        'login_role_app': get_role_app(MACHINE_ROLE),
        'combined_mobile_login': True,
        'login_step': 'pin',
    }, status=status)


@never_cache
@require_http_methods(['GET', 'POST'])
def machine_excavator_manage(request, equipment_id):
    from .active_role import role_session_state
    from .views import log_admin_action, require_admin_access

    access = require_admin_access(request)
    if not access or not role_session_state(request, access)['is_active']:
        raise Http404
    equipment = eligible_machine_queryset().filter(pk=equipment_id).first()
    slot = machine_slot(equipment) if equipment else None
    if not slot or machine_for_slot(slot) != equipment:
        raise Http404
    pin = None
    error = ''
    if request.method == 'POST':
        action = request.POST.get('action')
        if action not in {'issue', 'disable'}:
            raise Http404
        try:
            pin = set_machine_access(equipment, enabled=action == 'issue')
        except (ValidationError, Role.DoesNotExist):
            error = 'Доступ не изменился. Проверьте карточку техники и активность роли Экскаваторщика.'
        else:
            log_admin_action(
                access.employee,
                'Выдан PIN подрядной машины' if pin else 'Отключён доступ подрядной машины',
                equipment,
            )
    login_path = reverse('machine_excavator_login', args=[slot])
    return render(request, 'users/excavator_machine_manage.html', {
        'equipment': equipment,
        'pin': pin,
        'error': error,
        'login_url': (
            'https://excavator.driverform.ru' + login_path
            if request.get_host().split(':')[0].endswith('driverform.ru')
            else request.build_absolute_uri(login_path)
        ),
        'enabled': machine_access_queryset(equipment).filter(is_active=True).exists(),
    })

"""Сбор падений, случившихся на телефоне сотрудника.

Ошибка в приложении у водителя никуда не попадала: человек видел сломанный
экран, а система об этом не знала. При полусотне человек это значит, что
большая часть проблем осталась бы невидимой, и о ходе теста пришлось бы судить
по тишине, которая ничего не значит.

Сюда приходит только то, что нужно для разбора: что упало, где, у кого и на
какой версии. Ни ввода человека, ни содержимого экранов.
"""

from __future__ import annotations

import json
import re
import time

from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .active_role import role_session_state
from .live_monitor import validated_screen_version
from .models import ClientErrorReport, EmployeeAccess

# Изолированный канал в существующем журнале клиентской диагностики.
WAYBILL_SOURCE = 'driver-waybill-v1:'
WAYBILL_RESULTS = frozenset({'copied', 'selection', 'manual', 'copy_failed', 'build_failed', 'changed'})


# Один и тот же сломанный экран у полусотни людей не должен залить журнал.
MAX_MESSAGE = 500
MAX_SOURCE = 300
MAX_STACK = 2000


def _clip(value, limit):
    return str(value or '').strip()[:limit]


@csrf_exempt
@require_POST
def client_error_report_view(request):
    """Принимает падение с телефона.

    Без проверки CSRF: отчёт уходит из обработчика ошибок, где страница может
    быть уже сломана и токена под рукой нет. Записывается только то, что
    прислали, никаких действий над данными сотрудника это не делает.
    """
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Некорректный отчёт.'}, status=400)

    message = _clip(payload.get('message'), MAX_MESSAGE)
    if not message:
        return JsonResponse({'ok': False, 'error': 'Пустой отчёт.'}, status=400)

    if _clip(payload.get('source'), MAX_SOURCE).startswith(WAYBILL_SOURCE):
        return HttpResponse(status=400)
    state = role_session_state(request)
    access = state.get('access') if state.get('authenticated') else None

    ClientErrorReport.objects.create(
        employee=access.employee if access else None,
        role_code=(access.role.code if access and access.role_id else '') or _clip(payload.get('role'), 64),
        app_version=_clip(payload.get('appVersion'), 64),
        screen=_clip(payload.get('screen'), 120),
        message=message,
        source=_clip(payload.get('source'), MAX_SOURCE),
        stack=_clip(payload.get('stack'), MAX_STACK),
        user_agent=_clip(request.headers.get('User-Agent'), 300),
    )
    return JsonResponse({'ok': True})


@require_POST
def driver_waybill_result_view(request):
    """Фиксирует только результат подготовки. Не читает путёвку и не изменяет смену."""
    if getattr(request, 'observer_mode', False):
        return HttpResponse(status=403)
    state = role_session_state(request)
    access = state.get('access')
    if not (state.get('authenticated') and state.get('is_active') and access
            and access.role.code == 'driver' and request.POST.get('access') == str(access.pk)):
        return HttpResponse(status=403)

    fields = {'access', 'event', 'outcome', 'version', 'shift', 'at'}
    if set(request.POST) != fields or any(len(request.POST.getlist(k)) != 1 for k in fields):
        return HttpResponse(status=400)
    event = request.POST['event']
    result = request.POST['outcome']
    version = validated_screen_version('driver', request.POST['version'])
    shift = request.POST['shift']
    at = request.POST['at']
    if (result not in WAYBILL_RESULTS or not version
            or not re.fullmatch(r'[a-f0-9]{32}', event)
            or not re.fullmatch(r'0|[1-9][0-9]{0,17}', shift)
            or not re.fullmatch(r'[1-9][0-9]{12}', at)
            or not -300_000 <= int(time.time() * 1000) - int(at) <= 86_400_000):
        return HttpResponse(status=400)

    # Смена может быть уже закрыта при доставке или ещё не иметь серверного ID.
    if shift != '0':
        from shifts.models import EmployeeShift
        if not EmployeeShift.objects.filter(pk=shift, employee_id=access.employee_id).exists():
            return HttpResponse(status=400)

    source = WAYBILL_SOURCE + event
    screen = f'waybill.{result}.{shift}.{at}'
    with transaction.atomic():
        # Одновременная отправка из двух вкладок или потерянный ответ.
        EmployeeAccess.objects.select_for_update().get(pk=access.pk)
        row, created = ClientErrorReport.objects.get_or_create(
            employee_id=access.employee_id, role_code='driver', source=source,
            defaults={'screen': screen, 'app_version': version, 'message': result},
        )
        if not created and (row.screen != screen or row.app_version != version):
            return HttpResponse(status=409)
    response = HttpResponse(status=204)
    response['X-Driver-Waybill-Event'] = event
    response['Cache-Control'] = 'private, no-store'
    return response

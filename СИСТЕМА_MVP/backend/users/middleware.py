from urllib.parse import parse_qsl, urlencode

from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect
from django.utils import timezone

from .active_role import ACTIVE_ROLE_CODE_SESSION_KEY, SAFE_ROLE_SWITCH_METHODS, role_session_state
from .context_processors import NATIVE_APP_COOKIE, native_app_marker_in_user_agent
from .contractor_board_access import BOARD_SESSION_KEY
from .role_apps import CONTRACTOR_DISPATCHER
from .session_device import (
    personal_session_age_seconds,
    personal_session_expiry,
    personal_session_renew_interval_seconds,
)
from .live_monitor import apply_observer_mode


class NativeAppMarkerMiddleware:
    """Запоминает в cookie, что человек сидит в нашем Android-приложении.

    Опознание по одному User-Agent оказалось ненадёжным. Нативная оболочка
    дописывает в него метку «CopperResourcesNative/<профиль>», но service
    worker перехватывает переходы между страницами и переотправляет их своим
    `fetch()` — уже из собственного контекста, где надстройка Capacitor к
    User-Agent не действует. В итоге часть запросов приходит с меткой, а
    часть — без, от одного и того же приложения. Поймано 29.08.2026: выход
    из приложения (`GET /logout/` с referer страницы экскаваторщика) пришёл
    без метки, сервер счёл его браузерным и показал экран «Установите
    приложение» внутри уже установленного приложения.

    Cookie переживает переотправку через service worker, потому что тот
    сохраняет учётные данные для запросов на свой же домен. Достаточно
    одного запроса с меткой — дальше признак держится сам.

    Браузер на том же телефоне эту cookie не подхватит: у приложения и у
    браузера отдельные хранилища, а куки ролевых приложений намеренно
    host-only (см. SESSION_COOKIE_DOMAIN в настройках).
    """

    # Год: приложение стоит на телефоне долго, а признак не секретный и не
    # даёт никаких прав — он влияет только на то, показывать ли предложение
    # установить приложение.
    COOKIE_MAX_AGE = 60 * 60 * 24 * 365

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (
            native_app_marker_in_user_agent(request)
            and request.COOKIES.get(NATIVE_APP_COOKIE) != '1'
        ):
            response.set_cookie(
                NATIVE_APP_COOKIE,
                '1',
                max_age=self.COOKIE_MAX_AGE,
                samesite='Lax',
                secure=request.is_secure(),
                httponly=False,
            )
        return response


class ObserverModeMiddleware:
    unsafe_methods = {'POST', 'PUT', 'PATCH', 'DELETE'}
    # Адреса, ведущие из приложения наружу: там пропуск не действует и вызвал бы
    # отказ вместо страницы входа.
    exit_paths = {'/', '/login/', '/logout/', '/activate-access/', '/home/'}

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _log_control_action(request, response):
        """Записываем, кто действовал на самом деле.

        Действие в режиме управления уходит в систему от имени сотрудника. Без
        этой записи в журнале осталось бы, что смену закрыл водитель, и на спор
        «я этого не делал» ответить было бы нечем. А по этим данным людям платят.
        """
        if request.method not in ObserverModeMiddleware.unsafe_methods:
            return
        if not getattr(request, 'observer_control', False):
            return
        if response.status_code >= 400:
            return
        from .models import AdminActionLog

        target = request.observer_access
        actor = request.observer_actor_access
        AdminActionLog.objects.create(
            actor=actor.employee,
            action='Действие от имени сотрудника',
            action_code='admin_control_action',
            object_type='EmployeeAccess',
            object_id=str(target.pk),
            object_repr=f'{target.employee} / {target.role.name}',
            new_value=f'{request.method} {request.path}',
            comment='Выполнено администратором в режиме управления',
        )

    @classmethod
    def _keep_token_on_redirect(cls, request, response, token):
        """Перенаправление внутри приложения не должно ронять пропуск.

        Пропуск живёт в адресе, а не в сессии: настоящую сессию сотрудника мы
        намеренно не трогаем. Но сервер часто отвечает перенаправлением — и
        адрес в Location собран без пропуска, поэтому следующий запрос приходит
        уже без него, а администратора выбрасывает из приложения на середине
        работы. Дописываем пропуск, пока не ушли на другой хост.
        """
        location = response.headers.get('Location', '') if hasattr(response, 'headers') else ''
        if not location or location.startswith(('http://', 'https://', '//')):
            return
        path, _, fragment = location.partition('#')
        path, _, query = path.partition('?')
        if path in cls.exit_paths:
            return
        params = parse_qsl(query, keep_blank_values=True)
        if any(key == 'observe' for key, _ in params):
            return
        params.append(('observe', token))
        rebuilt = f'{path}?{urlencode(params)}'
        if fragment:
            rebuilt = f'{rebuilt}#{fragment}'
        response.headers['Location'] = rebuilt

    def __call__(self, request):
        token = (
            request.GET.get('observe', '').strip()
            or request.headers.get('X-Observer-Token', '').strip()
        )
        if not token:
            request.observer_mode = False
            return self.get_response(request)
        # Разбираем пропуск раньше запрета: только из него видно, наблюдение это
        # или управление. Раньше запрет стоял первым и резал любое действие.
        try:
            apply_observer_mode(request, token)
        except ValidationError as error:
            return HttpResponseForbidden('; '.join(error.messages))
        if request.method in self.unsafe_methods and not getattr(request, 'observer_control', False):
            return HttpResponseForbidden('Режим наблюдения не разрешает изменяющие действия.')
        response = self.get_response(request)
        self._log_control_action(request, response)
        if 300 <= response.status_code < 400:
            self._keep_token_on_redirect(request, response, token)
        response['Cache-Control'] = 'private, no-store'
        response['X-Robots-Tag'] = 'noindex, nofollow'
        return response


class PersonalSessionRenewalMiddleware:
    renewal_exempt_paths = {'/realtime/state/'}
    renewal_exempt_fragments = {
        'driver',
        'excavator',
        'dispatcher',
        'mining_master',
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        session = request.session
        if not session.get('employee_access_id') or self._renewal_is_exempt(request):
            return response
        # Длинную старую cookie укорачиваем только на изменяющем запросе:
        # read-only GET не должен писать django_session вообще.
        if request.method not in SAFE_ROLE_SWITCH_METHODS and self._session_expiry_is_too_long(session):
            session.set_expiry(personal_session_expiry())
        elif session.get('device_kind') == 'personal' and self._renewal_is_due(session):
            # Продление — только для явно личных сессий и не чаще интервала.
            session.set_expiry(personal_session_expiry())
        return response

    @classmethod
    def _renewal_is_exempt(cls, request):
        return (
            request.path in cls.renewal_exempt_paths
            or request.GET.get('_operational_fragment', '').strip()
            in cls.renewal_exempt_fragments
        )

    @staticmethod
    def _remaining_seconds(session):
        try:
            return session.get_expiry_age(modification=timezone.now())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _stored_relative_expiry(session):
        stored_expiry = session.get('_session_expiry')
        if isinstance(stored_expiry, int) and not isinstance(stored_expiry, bool):
            return stored_expiry
        return None

    @classmethod
    def _session_expiry_is_too_long(cls, session):
        """Срок больше действующего: старая годовая cookie (clamp один раз)."""
        stored_expiry = cls._stored_relative_expiry(session)
        if stored_expiry is not None:
            # 0 — сессия до закрытия браузера, её не трогаем.
            return stored_expiry > personal_session_age_seconds()
        remaining = cls._remaining_seconds(session)
        return remaining is not None and remaining > personal_session_age_seconds()

    @classmethod
    def _renewal_is_due(cls, session):
        stored_expiry = cls._stored_relative_expiry(session)
        if stored_expiry is not None:
            # Старый относительный срок (например, год в секундах) конвертируем
            # один раз; 0 — до закрытия браузера, это не legacy-срок.
            return stored_expiry > personal_session_age_seconds()
        remaining = cls._remaining_seconds(session)
        if remaining is None:
            return False
        return remaining <= personal_session_renew_interval_seconds()


class ActiveRoleSessionMiddleware:
    # У общего пульта есть отдельная выборка по организации. Команды, общие
    # отчёты, диагностика и realtime остаются закрыты.
    contractor_paths = frozenset({
        '/', '/start/', '/home/', '/logout/',
        '/contractor/login/', '/contractor/control/', '/dispatcher/control/',
        '/contractor/manifest.webmanifest', '/contractor/sw.js',
    })
    allowed_unsafe_paths = {
        '/',
        '/contractor/login/',
        '/activate-access/',
        # Shared tablet must accept the next employee after the old access expired.
        '/mining-master/tablet/login/',
        '/mining-master/tablet/activate/',
        '/mining-master/tablet/logout/',
        '/mining-master/tablet/field-sync/',
        '/realtime/stream/',  # POST uses the tablet's signed shift proof, not the WebView session.
        # Taking the session back is the one action an inactive role must still
        # be able to perform — otherwise there is no way out but retyping the PIN.
        '/reclaim-session/',
        # Выбор приложения после единого входа сам делает роль активной —
        # его нельзя блокировать, когда предыдущая роль уже неактивна.
        '/apps/choose/',
        # Подписка на уведомления и отметка о показе ничего не меняют в работе,
        # но должны работать и когда роль переведена в просмотр.
        '/push/subscribe/',
        '/push/unsubscribe/',
        '/push/shown/',
        '/push/test/',
        '/driver/push/native/',
        '/excavator/push/native/',
        '/logout/',
        '/clerk/login/',
        '/oup/login/admin/',
        '/settlement/login/',
        '/timekeeper/login/',
        '/timekeeper/logout/',
        '/excavator/contractor/',
        '/excavator/contractor/528/',
        '/excavator/contractor/530/',
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        state = role_session_state(request)
        request.role_session_state = state
        request.role_access_is_active = state['is_active']
        access = state.get('access')
        contractor_session = (
            BOARD_SESSION_KEY in request.session
            or request.session.get(ACTIVE_ROLE_CODE_SESSION_KEY) == CONTRACTOR_DISPATCHER
            or (access and access.role.code == CONTRACTOR_DISPATCHER)
        )
        request.contractor_dispatcher_viewer = contractor_session
        if contractor_session and request.path_info not in self.contractor_paths:
            return HttpResponseForbidden('Нет доступа к разделу.')
        if contractor_session and request.path_info in {'/', '/start/', '/home/'}:
            return redirect('dispatcher_control')
        if (
            request.method not in SAFE_ROLE_SWITCH_METHODS
            and request.path not in self.allowed_unsafe_paths
            and request.session.get('employee_access_id')
            and not state['is_active']
        ):
            message = 'Роль неактивна — доступен только просмотр'
            wants_json = (
                'application/json' in (request.headers.get('Accept') or '')
                or 'application/json' in (request.headers.get('Content-Type') or '')
                or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            )
            if wants_json:
                return JsonResponse(
                    {'ok': False, 'error': message, 'code': 'inactive_role'},
                    status=409,
                )
            return HttpResponse(message, status=409, content_type='text/plain; charset=utf-8')
        return self.get_response(request)

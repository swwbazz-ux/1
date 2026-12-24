"""Employee access to the crew board is independent of permission to edit plans."""
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode

from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_safe

from core.production_time import business_localtime, production_day_bounds, production_shift_context
from users import views as user_views
from users.active_role import role_session_state
from users.app_catalog import crew_install_url
from users.employee_applications import managed_selection
from users.excavator_machine_access import BOARD_ACTOR_PREFIX, MACHINE_ACTOR_PREFIX
from users.role_apps import ROLE_ICON_VERSION

from .crew_activity import CrewActivity
from .crew_excel_import import CREW_EXPORT_HEADERS
from .crew_history import editions_for_day
from .crew_reserve import ReserveHistory, sheet_reserve
from .crew_viewer import crew_groups
from .deputy_views import CREW_REPORT_ROLES, _crew_excel_equipment, _employee_short_name


SHELL_VERSION = 'crew-viewer-v13'
MIN_DAY = date(1900, 1, 1)


def _reserve_rows(groups):
    """Keep HR titles and the deputy's export intact. Only abbreviate haul truck drivers here."""
    for group in groups:
        title = group['profession']
        normalized = ' '.join(title.casefold().split()).replace('автомобиля,', 'автомобиля')
        haul_driver = normalized.startswith((
            'водитель автомобиля занятый на транспортировании горной массы',
            'водитель автосамосвала', 'водитель самосвала', 'водитель белаз',
        ))
        for name in group['names']:
            yield {'job': 'Водитель а/с' if haul_driver else title, 'full_job': title, 'name': name}


def _crew_destination(value):
    """Only the board and its dated history can be login destinations."""
    path, _, query = value.partition('?')
    if path != reverse('crew_viewer_history'):
        return reverse('crew_viewer')
    params = {k: v for k, v in parse_qsl(query) if k in ('date', 'at')}
    return path + ('?' + urlencode(params) if params else '')


@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def crew_login(request):
    destination = _crew_destination(request.GET.get('next', request.POST.get('next', '')))
    return user_views.login_view(
        request, forced_next_url=destination, activation_route='crew_viewer_activate',
    )


@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def crew_activate(request):
    response = user_views.activate_access_view(request)
    if response.get('Location') == reverse('login'):
        return redirect('crew_viewer')
    return response


@never_cache
@require_GET
def crew_logout(request):
    response = user_views.logout_view(request)
    if response.get('Location') == reverse('login'):
        return redirect('crew_viewer')
    return response


@never_cache
@require_safe
def crew_viewer(request, *, history=False):
    state = getattr(request, 'role_session_state', None) or role_session_state(request)
    access = state.get('access')
    # Keep host-only sessions on their original host. Only installation needs
    # to leave the scope of the legacy Driver Form application.
    install_url = crew_install_url(request) if request.get_host().lower().split(':')[0] == 'driverform.ru' else ''
    if not access:
        if history:
            query = urlencode({'next': _crew_destination(request.get_full_path())})
            return redirect(f"{reverse('crew_viewer')}?{query}")
        destination = _crew_destination(request.GET.get('next', ''))
        query = urlencode({'form': '1', 'next': destination})
        if install_url and destination != reverse('crew_viewer'):
            install_url += '?' + urlencode({'next': destination})
        return render(request, 'assignments/crew_viewer_install.html', {
            'shell_version': SHELL_VERSION,
            'crew_install_url': install_url,
            'login_url': f"{reverse('crew_viewer_login')}?{query}",
        })
    if (
        not state['authenticated'] or not state['is_active'] or state.get('observer_mode')
        or access.employee.personnel_number.startswith((MACHINE_ACTOR_PREFIX, BOARD_ACTOR_PREFIX))
    ):
        return render(request, 'assignments/crew_viewer_error.html', {
            'message': 'Для просмотра войдите под своей действующей учётной записью.',
            'reauthenticate': True,
        }, status=403)

    policy = managed_selection(access.employee)
    if policy and not policy.crew_allowed:
        return render(request, 'assignments/crew_viewer_error.html', {
            'message': 'Просмотр расстановки отключён. Обратитесь к администратору.',
            'access_denied': True,
        }, status=403)
    if request.method == 'HEAD':
        return HttpResponse()

    now = timezone.now()
    shift = production_shift_context(now)
    today = shift.production_date
    day = today
    if history and 'date' in request.GET:
        raw = request.GET['date']
        try:
            day = date.fromisoformat(raw)
            if day.isoformat() != raw or day < MIN_DAY or day > today:
                raise ValueError
        except ValueError:
            return render(request, 'assignments/crew_viewer_error.html', {
                'message': 'Выберите текущие или прошедшие производственные сутки.',
            }, status=400)

    editions = editions_for_day(day, CREW_REPORT_ROLES, now=now, include_equipment=_crew_excel_equipment,
                                precise=history)
    key = request.GET.get('at', '') if history else ''
    reserve_history = ReserveHistory(day, now, editions) if history else None
    activity = None
    if not history or key == 'published':
        edition = editions[0]
    elif not key or key.startswith('event-'):
        activity = CrewActivity(day, now, editions, reserve_events=reserve_history.events)
        edition = activity.select(key)
    else:
        edition = next((item for item in editions if item.key == key), None)
    if not edition:
        return render(request, 'assignments/crew_viewer_error.html', {
            'message': 'Эта версия недоступна. Выберите дату ещё раз.',
        }, status=409)
    cutoff = None
    if key:
        # The last edition's repair cutoff extends to 07:00 or now. For a
        # publication, the reserve must instead match the instant of publication.
        moment = activity.selected['moment'] if activity else edition.effective_at or production_day_bounds(day)[0]
        cutoff = moment + timedelta(microseconds=1)
    reserve, reserved_ids = sheet_reserve(day, edition, activity, history=reserve_history if key or day != today else None,
                                          cutoff=cutoff)
    groups = crew_groups(edition, day=day, now=now, current=not history, viewer_id=access.employee_id,
                         activity=activity, reserved_ids=reserved_ids)
    return render(request, 'assignments/crew_viewer.html', {
        'viewer': _employee_short_name(access.employee.full_name),
        'crew_install_url': install_url,
        'show_app_switch': bool(policy and user_views._own_catalog_apps(access.employee, managed=True)),
        'shell_version': SHELL_VERSION,
        'history': history,
        'day': day,
        'today': today,
        'previous': day - timedelta(days=1) if day > MIN_DAY else None,
        'following': day + timedelta(days=1) if day < today else None,
        'columns': CREW_EXPORT_HEADERS,
        'now_label': business_localtime(now).strftime('%d.%m.%Y в %H:%M'),
        'current_shift': shift.shift_type if not history else '',
        'editions': [item for item in editions if item.plans],
        'activity': activity,
        'selected_key': key,
        'edition': edition,
        'published_label': business_localtime(edition.published).strftime('%d.%m.%Y в %H:%M') if edition.published else '',
        'groups': groups,
        'reserve': reserve,
        'reserve_rows': list(_reserve_rows(reserve)),
        'reserve_count': len(reserved_ids),
        'count': sum(len(group['rows']) for group in groups),
    })


@require_safe
def manifest(request):
    home = reverse('crew_viewer')
    response = JsonResponse({
        'id': home, 'start_url': home, 'scope': home, 'display': 'standalone',
        'name': 'Расстановка', 'short_name': 'Расстановка', 'lang': 'ru',
        'description': 'Фактическая расстановка сотрудников по технике и история по датам.',
        'theme_color': '#ffffff', 'background_color': '#ffffff',
        'icons': [
            {'src': static(f'img/pwa/crew-{variant}.png') + f'?v={ROLE_ICON_VERSION}',
             'sizes': f'{size}x{size}', 'type': 'image/png', 'purpose': purpose}
            for variant, size, purpose in (
                ('180', 180, 'any'), ('192', 192, 'any'), ('512', 512, 'any'),
                ('maskable-512', 512, 'maskable'),
            )
        ],
        'shortcuts': [{'name': 'История расстановок', 'url': reverse('crew_viewer_history')}],
    }, content_type='application/manifest+json')
    response['Cache-Control'] = 'no-cache'
    return response


@require_safe
def worker(request):
    response = render(request, 'assignments/crew_viewer_sw.js', {'version': SHELL_VERSION},
                      content_type='application/javascript')
    response['Service-Worker-Allowed'] = reverse('crew_viewer')
    response['Cache-Control'] = 'no-cache'
    return response

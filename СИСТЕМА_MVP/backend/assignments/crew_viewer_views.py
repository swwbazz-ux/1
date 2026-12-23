"""Employee access to the crew board is independent of permission to edit plans."""
from datetime import date, timedelta
from urllib.parse import urlencode

from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from core.production_time import business_localtime, production_shift_context
from users.active_role import role_session_state
from users.excavator_machine_access import BOARD_ACTOR_PREFIX, MACHINE_ACTOR_PREFIX
from users.role_apps import ROLE_ICON_VERSION

from .crew_activity import CrewActivity
from .crew_excel_import import CREW_EXPORT_HEADERS
from .crew_history import editions_for_day
from .crew_viewer import crew_groups
from .deputy_views import CREW_REPORT_ROLES, _crew_excel_equipment, _employee_short_name


SHELL_VERSION = 'crew-viewer-v4'
MIN_DAY = date(1900, 1, 1)


@never_cache
@require_safe
def crew_viewer(request, *, history=False):
    state = getattr(request, 'role_session_state', None) or role_session_state(request)
    access = state.get('access')
    if not access:
        query = urlencode({'form': '1', 'next': request.get_full_path()})
        return redirect(f"{reverse('login')}?{query}")
    if (
        not state['authenticated'] or not state['is_active'] or state.get('observer_mode')
        or access.employee.personnel_number.startswith((MACHINE_ACTOR_PREFIX, BOARD_ACTOR_PREFIX))
    ):
        return render(request, 'assignments/crew_viewer_error.html', {
            'message': 'Для просмотра войдите под своей действующей учётной записью.',
            'reauthenticate': True,
        }, status=403)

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
    activity = None
    if not history or key == 'published':
        edition = editions[0]
    elif not key or key.startswith('event-'):
        activity = CrewActivity(day, now, editions)
        edition = activity.select(key)
    else:
        edition = next((item for item in editions if item.key == key), None)
    if not edition:
        return render(request, 'assignments/crew_viewer_error.html', {
            'message': 'Эта версия недоступна. Выберите дату ещё раз.',
        }, status=409)
    groups = crew_groups(edition, day=day, now=now, current=not history, viewer_id=access.employee_id,
                         activity=activity)
    return render(request, 'assignments/crew_viewer.html', {
        'viewer': _employee_short_name(access.employee.full_name),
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
        'count': sum(len(group['rows']) for group in groups),
    })


@require_safe
def manifest(request):
    home = reverse('crew_viewer')
    response = JsonResponse({
        'id': home, 'start_url': home, 'scope': home, 'display': 'standalone',
        'name': 'Расстановка · Коппер Рисорсез', 'short_name': 'Расстановка', 'lang': 'ru',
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

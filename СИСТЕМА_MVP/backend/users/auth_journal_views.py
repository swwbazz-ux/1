from datetime import date

from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .active_role import role_session_state
from .auth_journal import APPS, AUTH_CODES, DENIED, STAGES, SUCCESS
from .models import AdminActionLog
from .views import require_admin_access


@never_cache
@require_GET
def system_admin_auth_journal(request):
    access = require_admin_access(request)
    if not access:
        return redirect('role_home')
    if getattr(request, 'observer_mode', False) or not role_session_state(request, access)['is_active']:
        return HttpResponseForbidden()

    events = AdminActionLog.objects.filter(action_code__in=AUTH_CODES)
    query = request.GET.get('q', '').strip()[:150]
    app = request.GET.get('app', '')
    stage = request.GET.get('stage', '')
    day = request.GET.get('day', '')
    result = request.GET.get('result', '')
    if query:
        events = events.filter(Q(object_repr__icontains=query) | Q(object_repr__icontains=query.title()))
    if app in APPS:
        events = events.filter(object_type=app)
    if stage in STAGES:
        events = events.filter(new_value=stage)
    if day:
        try:
            selected_day = date.fromisoformat(day)
        except ValueError:
            selected_day = None
        events = events.filter(created_at__date=selected_day) if selected_day else events.none()

    counts = events.aggregate(total=Count('pk'), denied=Count('pk', filter=Q(action_code=DENIED)))
    counts['success'] = counts['total'] - counts['denied']
    if result in ('success', 'denied'):
        events = events.filter(action_code=SUCCESS if result == 'success' else DENIED)
    else:
        result = ''
    page = Paginator(events.order_by('-created_at', '-pk'), 40).get_page(request.GET.get('page'))
    for entry in page.object_list:
        entry.app_label = APPS.get(entry.object_type, entry.object_type)
        entry.stage_label = STAGES.get(entry.new_value, entry.new_value)
        entry.succeeded = entry.action_code == SUCCESS
    return render(request, 'users/system_admin_auth_journal.html', {
        'access': access, 'page': page, 'counts': counts,
        'apps': APPS.items(), 'stages': STAGES.items(),
        'query': query, 'app': app, 'stage': stage, 'day': day, 'result': result,
    })

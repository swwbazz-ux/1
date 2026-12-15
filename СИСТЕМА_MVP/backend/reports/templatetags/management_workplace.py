from urllib.parse import urlencode

from core.production_time import production_work_date
from django import template
from django.urls import reverse
from django.utils import timezone
from users.access_auth import can_review_watch_extensions

from reports.dispatcher_duty import duration
from reports.views import parse_filter_date

register = template.Library()
register.filter('duty_duration', duration)


@register.inclusion_tag('reports/includes/management_workplace_header.html', takes_context=True)
def management_workplace_header(context, active, export_url=''):
    request = context['request']
    access = context['access']
    site_manager = access.role.code == 'site_manager'
    date = (
        parse_filter_date(request.GET.get('date'))
        or parse_filter_date(context.get('date_from_value'))
        or parse_filter_date(request.GET.get('date_from'))
        or parse_filter_date(request.GET.get('overview_date'))
        or context.get('selected_date')
        or production_work_date()
    )
    if active in {'dispatcher_duty', 'master_tablet_usage'}:
        date = context['selected_date']
    date_value = date.isoformat()
    shared_date = {'overview_date': date_value}
    summary_route = 'rotation_site_manager_home' if site_manager else 'management_dashboard'

    def item(key, label, route, params=None):
        query = urlencode(shared_date if params is None else params)
        url = reverse(route)
        return {'key': key, 'label': label, 'href': f'{url}?{query}' if query else url, 'active': key == active}

    links = [item('summary', 'Сводка', summary_route, {'date': date_value})]
    if access.role.code == 'manager' and not getattr(request, 'observer_mode', False):
        links.append(item('loading', 'Погрузка', 'management_loading', {}))
        links.append(item('shift_history', 'История смен', 'management_shift_history', {}))
        links.append(item('dispatcher_duty', 'Диспетчера', 'management_dispatcher_duty', {}))
        links.append(item('master_tablet_usage', 'Мастера', 'management_master_tablet_usage', {}))
        links.append(item('pilot_journal', 'Журнал испытаний', 'management_pilot_journal_daily', {}))
    if can_review_watch_extensions(request, access):
        queue_route = 'rotation_site_manager_queue' if site_manager else 'management_extensions'
        links.append(item('extensions', 'Продлёнка', queue_route))
    if access.role.code in {'manager', 'admin'}:
        links.append(item('registrations', 'Подключение', 'management_registration_dashboard', {'date': date_value}))
    links.extend((
        item('shift_analytics', 'Смена', 'shift_analytics_report', {'date': date_value}),
        item('dynamics', 'Динамика', 'management_dynamics', {'date_from': date_value, 'date_to': date_value}),
        item('daily', 'Сутки', 'customer_daily_report', {'date': date_value}),
        item('volume', 'Объемы', 'volume_report', {'date_from': date_value, 'date_to': date_value}),
        item('downtime', 'Простои', 'downtime_report', {'date_from': date_value, 'date_to': date_value}),
    ))
    if not site_manager:
        links.extend((
            item('mechanic', 'Механики', 'mechanic_dashboard'),
            item('pilot', 'Пилот', 'pilot_report_checklist'),
            item('feedback', 'Замечания', 'pilot_feedback'),
        ))
    if active == 'summary':
        export_url = f"{reverse('management_dashboard_export')}?{urlencode({'date': date_value})}"
    return {
        'links': links,
        'role_code': access.role.code,
        'overview_date': date,
        'generated_at': timezone.localtime(),
        'export_url': export_url,
    }

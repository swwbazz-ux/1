from urllib.parse import urlencode

from core.production_time import production_work_date
from django import template
from django.urls import reverse
from django.utils import timezone

from reports.views import parse_filter_date

register = template.Library()


@register.inclusion_tag("reports/includes/management_workplace_header.html", takes_context=True)
def management_workplace_header(context, active, export_url=""):
    request = context["request"]
    access = context["access"]
    date = (
        context.get("selected_date")
        or parse_filter_date(request.GET.get("date"))
        or parse_filter_date(context.get("date_from_value"))
        or production_work_date()
    )
    date_query = {"date": date.isoformat()}
    range_query = {"date_from": date.isoformat(), "date_to": date.isoformat()}
    summary = active == "summary"

    def item(key, label, route, params=None):
        url = reverse(route)
        if params:
            url += f"?{urlencode(params)}"
        return {"key": key, "label": label, "href": url, "active": key == active}

    links = [item("summary", "Сводка", "management_dashboard", date_query if summary else None)]
    if access.role.code in {"manager", "admin"}:
        links.append(item("registrations", "Подключение", "management_registration_dashboard"))
    links.extend(
        (
            item(
                "shift_analytics",
                "Смена",
                "shift_analytics_report",
                date_query if summary else None,
            ),
            item("dynamics", "Динамика", "management_dynamics", range_query if summary else None),
            item("daily", "Сутки", "customer_daily_report", date_query if summary else None),
            item("volume", "Объемы", "volume_report"),
            item("downtime", "Простои", "downtime_report"),
            item("mechanic", "Механики", "mechanic_dashboard"),
            item("pilot", "Пилот", "pilot_report_checklist"),
            item("feedback", "Замечания", "pilot_feedback"),
        )
    )
    if summary:
        export_url = reverse("management_dashboard_export") + "?" + urlencode(date_query)
    return {
        "links": links,
        "role_code": access.role.code,
        "overview_date": date,
        "generated_at": timezone.localtime(),
        "export_url": export_url,
    }

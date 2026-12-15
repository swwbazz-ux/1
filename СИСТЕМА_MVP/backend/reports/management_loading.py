"""Погрузка за производственные сутки. Отчёт и Excel используют одну выборку."""

from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal

from core.production_time import (
    business_localtime,
    production_shift_context,
    production_work_date_for_shift,
)
from django.conf import settings
from django.db.models import Case, Count, When
from django.db.models.functions import Coalesce, NullIf
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import render
from django.urls import reverse
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, Cell
from portal.services import active_employees
from trips.models import TripStatus

from .dispatcher_duty import management_duty_view
from .dispatcher_duty_period import PeriodForm
from .management_shift_history import equipment_fleets, scoped_loads
from .shift_analytics import capacity_rule_volume, trip_queryset_for_loading_range
from .views import style_management_export_sheet


def loading_report(date_from, date_to, employee_scope=None):
    trips = scoped_loads(trip_queryset_for_loading_range(date_from, date_to), employee_scope)
    # Mirror trip_report_volume, including explicit zero and missing completed volumes.
    # Group equal loads in SQL without constructing Trip objects or joining receipt events.
    groups = trips.order_by().values(
        'excavator_id', 'excavator__garage_number', 'rock_type_id', 'rock_type__name',
        'loading_shift__shift_type',
        reference=Coalesce('loading_shift__opened_at', 'completed_at', 'created_at'),
        unit_volume=Coalesce('volume_m3', Case(When(
            status__in=(TripStatus.LOADED_WAITING_UNLOAD, TripStatus.UNCONTROLLED),
            then=Coalesce(capacity_rule_volume(), NullIf('truck__model__body_volume_m3', Decimal(0))),
        ))),
    ).annotate(loads=Count('pk'))

    monthly = (date_to - date_from).days >= 62
    machines, rocks, totals = {}, {}, {}
    if employee_scope is None:
        # A directory entry alone does not establish access to a scoped site.
        excavators, _ = equipment_fleets()
        machines.update(excavators.filter(is_active=True).order_by().values_list('pk', 'garage_number'))
    for group in groups.iterator():
        machine, rock = group['excavator_id'], group['rock_type_id']
        machines[machine] = group['excavator__garage_number']
        rocks[rock] = group['rock_type__name']
        shift, at = group['loading_shift__shift_type'], group['reference']
        if shift:
            day = production_work_date_for_shift(at, shift)
        else:
            context = production_shift_context(at)
            day, shift = context.production_date, context.shift_type
        period = day.isoformat()[:7] if monthly else day.isoformat()
        row = totals.setdefault((machine, rock, period, shift), {
            'machine_id': machine, 'rock_id': rock, 'period': period, 'shift_type': shift,
            'volume_hundredths': 0, 'count': 0, 'missing': 0,
        })
        count = group['loads']
        row['count'] += count
        if group['unit_volume'] is None:
            row['missing'] += count
        else:
            row['volume_hundredths'] += int(group['unit_volume'] * 100) * count

    repeated = Counter(machines.values())
    for pk, number in machines.items():
        if not number or repeated[number] > 1:
            machines[pk] = f'{number or "Без номера"} · ID {pk}'
    return {'machines': machines, 'rocks': rocks, 'rows': list(totals.values()), 'monthly': monthly,
            'start': date_from.isoformat(), 'end': date_to.isoformat()}


def _export(report, machine, rock):
    rows = [r for r in report['rows'] if (not machine or str(r['machine_id']) == machine)
            and (not rock or str(r['rock_id']) == rock)]
    if not rows:
        return HttpResponseBadRequest('Для выбранной техники и породы нет погрузок за этот период.')
    workbook = Workbook()
    summary = workbook.active
    summary.title = 'По породам'
    detail = workbook.create_sheet('По сменам')
    totals = defaultdict(lambda: [0, 0, 0])

    def append(sheet, labels, amount, count, missing):
        cells = []
        for label in labels:
            cell = Cell(sheet, value=ILLEGAL_CHARACTERS_RE.sub('', label))
            cell.data_type = 's'
            cells.append(cell)
        sheet.append([*cells, Decimal(amount) / 100 if count > missing else None, count, missing])

    def labels(machine_id, rock_id):
        return report['machines'][machine_id], report['rocks'][rock_id]

    caption = f"Погрузка, {report['start']} — {report['end']} · обе смены"
    columns = ['Экскаватор', 'Порода', 'Объём, м³', 'Погрузки', 'Без объёма']
    summary.append([caption])
    summary.append(columns)
    detail.append([caption])
    detail.append(['Месяц' if report['monthly'] else 'Дата', 'Смена', *columns])
    for row in sorted(rows, key=lambda r: (r['period'], r['shift_type'], r['machine_id'], r['rock_id'])):
        pair = row['machine_id'], row['rock_id']
        facts = row['volume_hundredths'], row['count'], row['missing']
        append(detail, [row['period'], 'День' if row['shift_type'] == 'day' else 'Ночь', *labels(*pair)], *facts)
        for i, value in enumerate(facts):
            totals[pair][i] += value
    for pair, values in sorted(totals.items(), key=lambda item: labels(*item[0])):
        append(summary, labels(*pair), *values)
    append(summary, ['Итого', ''], *map(sum, zip(*totals.values())))
    for sheet in workbook:
        style_management_export_sheet(sheet)
        sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=sheet.max_column)
        sheet.freeze_panes = 'A3'
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="loading-{report["start"]}-{report["end"]}.xlsx"'
    workbook.save(response)
    return response


@management_duty_view
def management_loading(request, access):
    scope = None
    if settings.PORTAL_EMPLOYEE_SCOPE_PROVIDER:
        employees = active_employees()
        if not employees.filter(pk=access.employee_id).exists():
            return HttpResponseForbidden('Раздел доступен руководству участка.')
        scope = employees.order_by().values('pk')

    now = business_localtime()
    today = production_shift_context(now).production_date
    month = today.replace(day=1)
    previous = month - timedelta(days=1)
    presets = [
        ('Сегодня', today, today), ('7 дней', today - timedelta(days=6), today),
        ('Этот месяц', month, today), ('Прошлый месяц', previous.replace(day=1), previous),
    ]
    supplied = 'date_from' in request.GET or 'date_to' in request.GET
    form = PeriodForm(request.GET if supplied else {'date_from': month.isoformat(), 'date_to': today.isoformat()})
    context = {'form': form, 'access': access, 'loading': None, 'selected_date': today,
               'presets': presets, 'as_of': now}
    if form.is_valid():
        report = loading_report(**form.cleaned_data, employee_scope=scope)
        if request.GET.get('export') == 'xlsx':
            return _export(report, request.GET.get('machine'), request.GET.get('rock'))
        query = {'date_from': report['start'], 'date_to': report['end'], 'export': 'xlsx'}
        context.update(loading=report, export_url=reverse('management_loading', query=query) if report['rows'] else '')
    return render(request, 'reports/management_loading.html', context)

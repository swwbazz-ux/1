"""Печать резерва вахты и данные для изображения MAX."""
from textwrap import wrap

from django.http import Http404, JsonResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side

from core.production_time import business_localtime


def reserve_groups(rows):
    """Группируем по профессии. Однофамильцев с одинаковыми инициалами не объединяем."""
    from .deputy_views import _employee_short_name

    people = {row['employee_id']: row for row in rows}
    groups = {}
    for row in sorted(people.values(), key=lambda item: (
        item['profession'].casefold().replace('ё', 'е'),
        item['full_name'].casefold().replace('ё', 'е'), item['employee_id'],
    )):
        groups.setdefault(row['profession'], []).append(_employee_short_name(row['full_name']))
    return [{'profession': profession, 'names': names} for profession, names in groups.items()]


def reserve_lines(groups, width):
    """В общей расстановке укладываем несколько фамилий в строку, сохраняя инициалы."""
    for group in groups:
        line = ''
        for name in group['names']:
            if line and len(line) + 2 + len(name) > width:
                yield group['profession'], line
                line = ''
            line = f'{line}, {name}' if line else name
        if line:
            yield group['profession'], line


def _reserve_workbook(work_date, watch_name, groups):
    from .deputy_views import _excel_text, _portrait_print_setup

    book = Workbook()
    sheet = book.active
    sheet.title = 'Резерв'
    sheet.sheet_view.showGridLines = False
    sheet.merge_cells('A1:B1')
    sheet['A1'] = f'Резерв на {work_date:%d.%m.%Y} · {watch_name}'
    sheet['A1'].font = Font(name='Times New Roman', size=15, bold=True)
    sheet['A1'].alignment = Alignment(horizontal='center', vertical='center', shrink_to_fit=True)
    sheet.row_dimensions[1].height = 26
    sheet.append(['Профессия', 'Сотрудник'])
    for group in groups:
        for name in group['names']:
            sheet.append([_excel_text(group['profession']), _excel_text(name)])
    line = Side(style='thin', color='929292')
    border = Border(left=line, right=line, top=line, bottom=line)
    sheet.column_dimensions['A'].width = 56
    sheet.column_dimensions['B'].width = 36
    for cells in sheet.iter_rows(min_row=2):
        header = cells[0].row == 2
        for cell in cells:
            cell.font = Font(name='Times New Roman', size=12, bold=header)
            cell.border = border
            profession = cell.column == 1 and not header
            cell.alignment = Alignment(horizontal='center' if header else 'left', vertical='center',
                                       indent=0 if header else 1, wrap_text=profession, shrink_to_fit=not profession)
        lines = len(wrap(cells[0].value, 42)) or 1
        sheet.row_dimensions[cells[0].row].height = min(409, 5 + 16 * lines)
    sheet.freeze_panes = 'A3'
    sheet.print_title_rows = '1:2'
    sheet.print_area = f'A1:B{sheet.max_row}'
    _portrait_print_setup(sheet)
    return book


def reserve_export_response(*, fmt, access_id, work_date, watch_name, rows, version):
    from .deputy_views import _crew_excel_response

    groups = reserve_groups(rows)
    if not groups:
        raise Http404
    if fmt == 'xlsx':
        return _crew_excel_response(
            _reserve_workbook(work_date, watch_name, groups),
            f'reserve_{work_date}.xlsx', f'Резерв_{work_date:%d.%m.%Y}.xlsx',
        )
    if fmt != 'image':
        raise Http404
    response = JsonResponse({
        'access_id': access_id, 'plan_id': 'reserve', 'version': version,
        'date': work_date.strftime('%d.%m.%Y'), 'status': watch_name,
        'generated': business_localtime().strftime('%d.%m.%Y в %H:%M'),
        'columns': [], 'rows': [], 'reserve': groups,
    })
    response['Cache-Control'] = 'private, no-store, max-age=0'
    return response

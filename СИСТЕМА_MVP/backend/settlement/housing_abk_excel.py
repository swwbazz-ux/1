"""Workbook used by the АБК clerk. Each physical bed has one row per permanent watch."""

import re
from dataclasses import dataclass
from datetime import date
from io import BytesIO

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins


@dataclass(frozen=True)
class ExtensionPeriod:
    starts: date | None
    ends: date | None

    @property
    def label(self):
        start = f' с {self.starts:%d.%m.%Y}' if self.starts else ''
        end = f' по {self.ends:%d.%m.%Y}' if self.ends else ', дата окончания не указана'
        return f'На продлении{start}{end}'


@dataclass(frozen=True)
class BedRow:
    status: str = ''
    name: str = ''
    shift: str = ''
    equipment: str = ''
    position: str = ''
    organization: str = 'Копперс'
    starts: date | None = None
    ends: date | None = None
    comment: str = ''
    personnel: str = ''
    assignment: str = ''
    extension: ExtensionPeriod | None = None


# Widths in Excel character units, starting at B. The two forms differ by H:I.
_WIDTHS_5 = (
    13.7109375, 16.85546875, 26.140625, 17.42578125, 19.28515625, 23.140625,
    114.7109375, 108.5703125, 142.5703125, 19.42578125, 28.42578125, 70.85546875,
    23, 15.85546875, 16.85546875, 33, 59, 28.140625,
)
_WIDTHS_6 = (
    15.42578125, 15.5703125, 38.28515625, 25.28515625, 29.140625, 27.140625,
    145.7109375, 19.140625, 29.85546875, 71.85546875, 21.140625, 19.5703125,
    17.28515625, 36.85546875, 59.5703125, 102,
)
_DATES = ('Подразделение', 'Дата заселения', 'Дата выезда', 'Срок заселения')
_DETAILS = ('Строка отчёта АБК', 'Вахта', 'Этаж', 'Статус', 'Закрепление', 'Таб. №')
_THIN = Side(style='thin', color='000000')
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_NORMAL = Font(name='Times New Roman', size=20)
_BOLD = Font(name='Times New Roman', size=20, bold=True)
_EXTRA = Font(name='Times New Roman', size=24, bold=True)
_CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
_LEFT = Alignment(horizontal='left', vertical='center', wrap_text=True)
_RIGHT = Alignment(horizontal='right', vertical='center', wrap_text=True)
# The sample uses Office 2013 accents. openpyxl's default Office theme uses different colors.
_PEACH = PatternFill('solid', fgColor='FFF8CBAD')
_YELLOW = PatternFill('solid', fgColor='FFFFEB72')
_GREEN = PatternFill('solid', fgColor='FFC5E0B4')
_WHITE = PatternFill('solid', fgColor='FFFFFFFF')
_GREY = PatternFill('solid', fgColor='FFD9D9D9')


def _write(sheet, row, col, value, fill, *, font=_NORMAL, alignment=_CENTER):
    cell = sheet.cell(row, col, value)
    if isinstance(value, str):
        # A note, a name or an assignment may begin with '='.
        cell.data_type = 's'
    cell.font = font
    cell.alignment = alignment
    cell.fill = fill
    cell.border = _BORDER
    return cell


def _header(sheet, compact, caption):
    name = 8 if compact else 10
    last = name + 8
    sheet.sheet_view.zoomScale = sheet.sheet_view.zoomScaleNormal = 40
    sheet.sheet_format.defaultRowHeight = 36.75 if compact else 31.5
    sheet.sheet_properties.outlinePr.summaryBelow = False
    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.scale = 30
    sheet.page_setup.fitToHeight = 0
    sheet.page_setup.fitToWidth = 1
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_margins = PageMargins(left=0.23622, right=0.23622, top=0.74803, bottom=0.74803,
                                     header=0.31496, footer=0.31496)
    sheet.row_dimensions[1].height = 63 if compact else 65.25
    sheet.row_dimensions[2].height = 90 if compact else 76.5
    if compact:
        sheet.column_dimensions['A'].width = 11
    for col, width in enumerate(_WIDTHS_6 if compact else _WIDTHS_5, 2):
        dim = sheet.column_dimensions[get_column_letter(col)]
        dim.width = width
        dim.hidden = 4 <= col < name or col == name + 2
    title = _write(sheet, 1, 2, sheet.title, _GREEN, font=Font(name='Times New Roman', size=36, bold=True),
                   alignment=Alignment(horizontal='center'))
    sheet.merge_cells(start_row=1, start_column=2, end_row=1, end_column=last)
    title.comment = Comment(caption, 'Делопроизводитель', width=370, height=116)
    headers = ['Блок', 'Номер кровати', *_DATES]
    if not compact:
        headers.extend(('Примечание', None))
    headers.extend((('  ' if compact else '') + 'Ф.И.О. сотрудника', 'Смена', None, 'Должность', *_DATES, 'Комментарии'))
    for col, label in enumerate(headers, 2):
        _write(sheet, 2, col, label, _GREEN if compact or col >= name + 4 else _PEACH,
               font=_EXTRA if not compact and col in (8, 9) else _BOLD)
    for col, label in enumerate(_DETAILS, last + 2):
        sheet.column_dimensions[get_column_letter(col)].hidden = True
        _write(sheet, 2, col, label, _GREEN, font=_BOLD)
    return name


def _term(sheet, row, col):
    start, end = (f'{get_column_letter(index)}{row}' for index in (col - 2, col - 1))
    sheet.cell(row, col).value = f'=IF(AND(COUNT({start}:{end})=2,{end}>={start}),INT({end})-INT({start}),"")'


def _bed_line(sheet, row, name, bed, floor, entry, watch, name_alignment, selected, unavailable):
    # D:G in the sample are an earlier period. Do not copy archived stays into this report.
    vacant = entry.status == 'Свободно'
    occupant = 'СВОБОДНО' if vacant else entry.name
    note = entry.extension.label if entry.extension else entry.comment
    values = [bed, entry.organization, None, None, None]
    if name == 10:
        values.extend((None, None))
    values.extend((occupant, entry.shift, entry.equipment, entry.position, entry.organization,
                   entry.starts, entry.ends, None, note))
    for col, value in enumerate(values, 3):
        fill = _WHITE if col == name + 8 else _GREEN if col >= name + 4 else _PEACH
        if entry.extension and col in (name, name + 8):
            fill = _YELLOW
        cell = _write(sheet, row, col, value, _GREY if unavailable else fill,
                      font=_BOLD if col == 3 or (col == name and vacant) else _NORMAL,
                      alignment=name_alignment if col == name else _CENTER)
        if entry.extension and col == name:
            # Keep the name usable for matching and show the period without horizontal scrolling.
            cell.comment = Comment(note, 'Делопроизводитель', width=290, height=65)
        if col in (5, 6, name + 5, name + 6):
            cell.number_format = 'dd"."mm'
    _term(sheet, row, 7)
    _term(sheet, row, name + 7)
    # Keep the watch marker on the same row when a workbook is edited or filtered.
    status = 'На продлении' if entry.extension else entry.status
    details = ('Основная' if selected else 'Справочная', watch, floor, status, entry.assignment, entry.personnel)
    for col, value in enumerate(details, name + 10):
        _write(sheet, row, col, value, _WHITE)
    sheet.row_dimensions[row].height = 90 if name == 8 else 85.5


def _places(number):
    word = 'мест'
    if number % 100 not in range(11, 15):
        if number % 10 == 1:
            word = 'место'
        elif 2 <= number % 10 <= 4:
            word = 'места'
    return f'{number} {word}'


def build_abk_workbook(buildings, *, watches, current_index, selected, title):
    book = Workbook()
    book.remove(book.active)
    book.properties.title = title
    caption = (f'{title}\nВерхняя строка — {watches[0]}.\nНижняя строка — {watches[1]}.\n'
               'Сроки и свободные места указаны для выбранной вахты.')
    for building, rooms in buildings.items():
        sheet = book.create_sheet(re.sub(r'[\\/*?:\[\]]', '-', building)[:31])
        name = _header(sheet, building == 'КИС 6', caption)
        row = 3
        free = 0
        hidden_start = None
        for number, floor, unavailable, beds in rooms:
            first = row
            if unavailable and hidden_start is None:
                hidden_start = first
            for bed, pair in beds:
                if not unavailable and pair[selected].status == 'Свободно':
                    free += 1
                for index, entry in enumerate(pair):
                    # Names on duty go on the right. Empty and vacant cells keep the template layout.
                    align_right = index == current_index if entry.name else index == 1
                    _bed_line(sheet, row, name, bed, floor, entry, watches[index],
                              _RIGHT if align_right else _LEFT, index == selected, unavailable)
                    row += 1
            _write(sheet, first, 2, number, _GREY if unavailable else _PEACH, font=_BOLD)
            sheet.merge_cells(start_row=first, start_column=2, end_row=row - 1, end_column=2)
        if hidden_start:
            sheet.row_dimensions.group(hidden_start, row - 1, hidden=True)
            sheet.row_dimensions[hidden_start - 1].collapsed = True
        count = sheet.cell(1, name + 9, _places(free))
        count.font = Font(name='Arial', size=29, bold=True)
        sheet.auto_filter.ref = f'B2:{get_column_letter(name + 8)}{max(2, row - 1)}'
        sheet.print_area = f'A1:{get_column_letter(name + 9)}{row - 1}'
    output = BytesIO()
    book.save(output)
    book.close()
    output.seek(0)
    return output

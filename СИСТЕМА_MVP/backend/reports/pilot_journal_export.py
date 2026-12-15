"""Печатный журнал и рабочая таблица на одном листе Excel."""

from textwrap import TextWrapper

from django.http import HttpResponse
from django.utils.text import Truncator
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.page import PageMargins


HEADERS = ('Дата', 'Горные мастера', 'Горные диспетчеры', 'Жалобы водителей и экскаваторщиков',
           'Что ответственный сделал за мастера или диспетчера', 'Итог смены')
WIDTHS = (15, 29, 29, 27, 58, 29)
HEADER_ROW = 7
MAX_TABLE_LINES = 24
WORK_COLUMN = 5
MAX_WORK_LINES = 8


def count_lines(text, wrapper):
    return sum(max(1, len(wrapper.wrap(part))) for part in text.splitlines())


def write_text(cell, text, *, color='233B50', bold=False):
    cell.value = text
    cell.data_type = 's'
    cell.font = Font(name='Arial', size=11, color=color, bold=bold)
    cell.alignment = Alignment(vertical='top', wrap_text=True, indent=1)


def emphasize_role_status(cell, source, index):
    """Выделить подтверждённый статус каждой смены внутри общей дневной ячейки."""
    status_font = InlineFont(rFont='Arial', b=True, sz=11, color='233B50')
    rich_text = CellRichText()
    for label, texts in source:
        heading, separator, detail = ILLEGAL_CHARACTERS_RE.sub('', texts[index]).partition('\n')
        if rich_text:
            rich_text.append('\n')
        rich_text.append(TextBlock(status_font, f'{label}. {heading}'))
        if detail:
            rich_text.append(separator + detail)
    cell.value = rich_text


def append_long_notes(sheet, expanded):
    start = sheet.max_row + 2
    sheet.merge_cells(start_row=start, start_column=1, end_row=start, end_column=len(HEADERS))
    write_text(sheet.cell(start, 1), 'Подробные записи', bold=True)
    sheet.row_dimensions[start].height = 23
    wrapper = TextWrapper(width=124)
    for number, (table_cell, label, content) in enumerate(expanded, 1):
        header_row = sheet.max_row + 1
        table_cell.hyperlink = Hyperlink(ref=table_cell.coordinate, location=f"'Журнал испытаний'!A{header_row}")
        sheet.merge_cells(start_row=header_row, start_column=1, end_row=header_row, end_column=len(HEADERS))
        heading = sheet.cell(header_row, 1)
        write_text(heading, f'Примечание {number}. {label}', bold=True)
        heading.fill = PatternFill('solid', fgColor='E8EFF4')
        sheet.row_dimensions[header_row].height = 24
        lines = [line for part in content.splitlines() for line in (wrapper.wrap(part) or [''])]
        for offset in range(0, len(lines), 20):
            group = lines[offset:offset + 20]
            row = sheet.max_row + 1
            sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(HEADERS))
            write_text(sheet.cell(row, 1), '\n'.join(group))
            sheet.row_dimensions[row].height = 14 * len(group) + 10


def responsible_work(slot, *, compact=False):
    events = slot.get('interventions', ())
    measures = getattr(slot['entry'], 'measures', '')
    lines = []
    if events and compact:
        brief = slot.get('intervention_brief')
        lines.append(f'Операций — {len(events)}')
        if brief:
            lines[0] += f" · {brief['times']} · {brief['actor']}"
            if brief['sources']:
                lines.append(brief['sources'])
    else:
        lines.extend(events)
    if measures:
        note = Truncator(' '.join(measures.split())).chars(70) if compact else measures
        lines.append(f'Меры — {note}')
    return '\n'.join(lines)


def slot_text(slot):
    entry = slot['entry']

    def work(role):
        evidence = slot[f'{role}_evidence']
        assessment = evidence['label']
        if len(slot[role]) > 1 and evidence.get('brief'):
            assessment = evidence['brief']
        lines = [assessment]
        for fact in slot[role]:
            if fact['name']:
                lines.append(f"{fact['name']} — {fact['timing']}")
                if evidence['code'] == 'activity' and not fact['active']:
                    lines.append('Действия не зафиксированы.')
                if fact['text']:
                    lines.append(fact['text'])
            elif evidence['code'] not in ('future', 'missing') and fact['text'].rstrip('.') != assessment.rstrip('.'):
                lines.append(fact['text'])
        note = getattr(entry, f'{role}_note', '')
        if note:
            lines.append(f'Пояснение — {note}')
        return '\n'.join(lines)

    driver = slot['driver_count']
    excavator = slot['excavator_count']
    complaint_text = ''
    if slot['has_complaints']:
        if driver == 0 and excavator == 0 and not entry.complaints:
            complaint_text = 'Жалоб нет.'
        else:
            complaint_text = (
                f"Водители — {driver if driver is not None else 'нет сведений'}\n"
                f"Экскаваторщики — {excavator if excavator is not None else 'нет сведений'}"
            )
        if entry.complaints:
            complaint_text += '\n' + entry.complaints

    if not complaint_text and slot['phase'] == 'finished':
        complaint_text = 'Сведения не внесены'

    conclusion = entry.conclusion if entry else ''
    if not conclusion and slot['phase'] == 'finished':
        conclusion = 'Итог не внесён'
    return (
        work('master'), work('dispatcher'), complaint_text,
        responsible_work(slot), conclusion,
    )


def journal_workbook_response(days, date_from, date_to, generated_at):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Журнал испытаний'
    ink = '233B50'
    line = Side(style='thin', color='B7C5CF')
    sheet.sheet_view.showGridLines = False

    title_lines = (
        ('ООО «Коппер Рисорсез»', 11, True, 18),
        ('Горный участок № 2, площадка АО «Амур Минералс»', 10, False, 17),
        ('Журнал опытной эксплуатации', 16, True, 25),
        (f'Период с {date_from:%d.%m.%Y} по {date_to:%d.%m.%Y}', 11, True, 19),
        ('Ответственный за опытную эксплуатацию — Сергеев В. В.', 10, False, 17),
        (f'Сформировано {generated_at:%d.%m.%Y %H:%M} (Владивосток). '
         'Смены, операции, вмешательства — из ЕКИС. Жалобы, меры и итоги — вручную.', 10, False, 20),
    )
    for row, (text, size, bold, height) in enumerate(title_lines, 1):
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(HEADERS))
        cell = sheet.cell(row, 1, text)
        cell.font = Font(name='Arial', color=ink, size=size, bold=bold)
        cell.alignment = Alignment(vertical='center')
        sheet.row_dimensions[row].height = height

    for column, heading in enumerate(HEADERS, 1):
        cell = sheet.cell(HEADER_ROW, column, heading)
        cell.fill = PatternFill('solid', fgColor='EEE8D8' if column == len(HEADERS) else 'E8EFF4')
        cell.font = Font(name='Arial', color=ink, size=11, bold=True)
        cell.alignment = Alignment(vertical='center', wrap_text=True, indent=1)
        cell.border = Border(bottom=line, top=line)
    sheet.row_dimensions[HEADER_ROW].height = 36

    wrappers = [TextWrapper(width=int(width * .86)) for width in WIDTHS[1:]]
    empty = ('', '', 'Сведения не внесены', 'Нет записей', '—')
    expanded = []
    for day in days:
        source = [(slot['label'], slot_text(slot)) for slot in day['slots']]
        values = [
            '\n'.join(f'{label}. {texts[i]}' for label, texts in source if texts[i]) or empty[i]
            for i in range(len(HEADERS) - 1)
        ]
        sheet.append([day['date']])
        row = sheet.max_row
        date_cell = sheet.cell(row, 1)
        date_cell.number_format = 'dd.mm.yyyy'
        date_cell.font = Font(name='Arial', size=11, color=ink, bold=True)
        date_cell.fill = PatternFill('solid', fgColor='F3F6F8')
        date_cell.alignment = Alignment(vertical='top', horizontal='center')
        date_cell.border = Border(bottom=line)
        line_counts = []
        for column, (value, wrapper) in enumerate(zip(values, wrappers), 2):
            cleaned = ILLEGAL_CHARACTERS_RE.sub('', value)
            cell = sheet.cell(row, column)
            limit = MAX_WORK_LINES if column == WORK_COLUMN else MAX_TABLE_LINES
            if count_lines(cleaned, wrapper) > limit:
                label = f"{day['date']:%d.%m.%Y}. {HEADERS[column - 1]}"
                expanded.append((cell, label, cleaned))
                preview = ' '.join(cleaned.split()[:10])[:88].rstrip() + '…'
                if column in (2, 3):
                    role = 'master' if column == 2 else 'dispatcher'
                    preview = '\n'.join(f"{slot['label']}. {slot[f'{role}_evidence']['label']}"
                                        for slot in day['slots'])
                elif column == 4:
                    preview = '\n'.join(
                        f"{slot['label']}. Водители — {slot['driver_count'] if slot['driver_count'] is not None else 'нет сведений'}. "
                        f"Экскаваторщики — {slot['excavator_count'] if slot['excavator_count'] is not None else 'нет сведений'}."
                        for slot in day['slots'] if slot['has_complaints']
                    )
                elif column == WORK_COLUMN:
                    preview = '\n'.join(
                        f"{slot['label']}. {work}" for slot in day['slots']
                        if (work := responsible_work(slot, compact=True))
                    )
                cleaned = ILLEGAL_CHARACTERS_RE.sub('', f'{preview}\nПолный текст — примечание {len(expanded)}')
                write_text(cell, cleaned, color='1C5773')
            else:
                write_text(cell, cleaned)
                if column in (2, 3):
                    emphasize_role_status(cell, source, column - 2)
            cell.border = Border(bottom=line)
            line_counts.append(count_lines(cleaned, wrapper))
        sheet.row_dimensions[row].height = max(48, 14 * max(line_counts) + 10)
        sheet.cell(row, len(HEADERS)).fill = PatternFill('solid', fgColor='F6F2E8')

    for column, width in enumerate(WIDTHS, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.freeze_panes = f'B{HEADER_ROW + 1}'
    sheet.auto_filter.ref = f'A{HEADER_ROW}:{get_column_letter(len(HEADERS))}{sheet.max_row}'
    if expanded:
        append_long_notes(sheet, expanded)
    sheet.print_title_rows = f'{HEADER_ROW}:{HEADER_ROW}'
    sheet.print_area = sheet.dimensions
    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_margins = PageMargins(left=.3, right=.3, top=.35, bottom=.4, footer=.18, header=.15)
    sheet.oddFooter.right.text = 'Страница &P из &N'
    sheet.oddFooter.right.size = 9

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="pilot-journal-{date_from}-{date_to}.xlsx"'
    workbook.save(response)
    return response

"""Один лист Excel с теми же дневными строками, что и во вкладке."""

from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill


HEADERS = ('Дата', 'Горные мастера', 'Горные диспетчеры', 'Жалобы водителей и экскаваторщиков',
           'Сбои, предложения и меры', 'Итог дня')


def slot_text(slot):
    entry = slot['entry']

    def work(role):
        facts = ' '.join(f"{fact['name']} — {fact['text']}" if fact['name'] else fact['text']
                         for fact in slot[role])
        note = getattr(entry, f'{role}_note', '')
        return f'{facts}\n{note}' if note else facts

    driver = slot['driver_count']
    excavator = slot['excavator_count']
    details = [
        f"Водители — {driver if driver is not None else 'нет сведений'}",
        f"Экскаваторщики — {excavator if excavator is not None else 'нет сведений'}",
    ]
    if entry and entry.complaints:
        details.append(entry.complaints)

    return (
        work('master'), work('dispatcher'), '\n'.join(details),
        entry.measures if entry else '', entry.conclusion if entry else '',
    )


def journal_workbook_response(days, date_from, date_to):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Журнал испытаний'
    sheet.append(HEADERS)
    for cell in sheet[1]:
        cell.fill = PatternFill('solid', fgColor='233B50')
        cell.font = Font(bold=True, color='FFFFFF')
        cell.alignment = Alignment(vertical='center', wrap_text=True)
    sheet.row_dimensions[1].height = 30

    for day in days:
        source = [(slot['label'], slot_text(slot)) for slot in day['slots']]
        values = [
            '\n\n'.join(f'{label}. {texts[i]}' for label, texts in source if texts[i])
            for i in range(len(HEADERS) - 1)
        ]
        sheet.append([day['date']])
        row = sheet.max_row
        sheet.cell(row, 1).number_format = 'dd.mm.yyyy'
        for column, value in enumerate(values, 2):
            cell = sheet.cell(row, column, ILLEGAL_CHARACTERS_RE.sub('', value))
            cell.data_type = 's'
            cell.alignment = Alignment(vertical='top', wrap_text=True)
        sheet.cell(row, 1).alignment = Alignment(vertical='top')
        sheet.cell(row, 6).fill = PatternFill('solid', fgColor='F6EFE3')

    for column, width in zip('ABCDEF', (15, 41, 41, 38, 38, 42)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'B2'
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False
    sheet.print_title_rows = '1:1'
    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="pilot-journal-{date_from}-{date_to}.xlsx"'
    workbook.save(response)
    return response

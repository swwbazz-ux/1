from io import BytesIO

from docx import Document
from docx.shared import Mm, Pt, RGBColor
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from core.production_time import business_localtime
from references.models import Dormitory

from .bed_availability import active_prepared_bed_ids, active_reserved_bed_ids
from .intervals import occupancy_interval
from .models import PhysicalRoom


COLUMNS = (
    ('Этаж', 8), ('Комната', 11), ('Койка', 13), ('Статус', 23),
    ('Жилец', 37), ('Смена', 15), ('Техника / должность / организация', 43),
    ('Заселение', 22), ('Окончание проживания', 24), ('Закрепление', 28),
)


def _ordered_rooms(rooms):
    return sorted(rooms, key=lambda room: (room.dormitory.number, room.floor, room.number))


def _housing_room_groups(rooms, *, draft):
    """Общие заголовки и строки жильцов для Word и буфера обмена."""
    previous_building = None
    # Такой отступ сохраняется при вставке простого текста в мессенджер.
    gap = '\u00a0' * 8 + ' '
    for room in _ordered_rooms(rooms):
        lines = []
        for bed in room.beds.all():
            if draft:
                name = getattr(bed.prepared_map_bed, 'occupant_name', '')
            else:
                name = bed.active_occupancies[0].resident.display_name if bed.active_occupancies else ''
            name = ' '.join(name.split())
            if name:
                lines.append(f'{bed.get_block_display()}-{bed.position}{gap}{name}')
        if not lines:
            continue
        dormitory = room.dormitory
        headings = []
        if dormitory.number != previous_building:
            headings.append(f'КИС-{dormitory.number}' if dormitory.kind == Dormitory.Kind.OWN else str(dormitory))
            previous_building = dormitory.number
        headings.append(f'КОМНАТА № {room.number}')
        yield headings, lines


def build_housing_list_text(rooms, *, draft=None):
    result = []
    for headings, lines in _housing_room_groups(rooms, draft=draft):
        result.extend(headings)
        result.extend(lines)
    return '\n'.join(result)


def build_housing_word_export(rooms, *, draft=None):
    """По одному абзацу на строку, чтобы список можно было скопировать в MAX."""
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.top_margin = section.bottom_margin = Mm(15)
    style = document.styles['Normal']
    style.font.name = 'Arial'
    style.font.size = Pt(12)
    style.font.color.rgb = RGBColor(0, 0, 0)
    style.paragraph_format.space_before = style.paragraph_format.space_after = Pt(0)
    style.paragraph_format.line_spacing = 1.0

    for headings, lines in _housing_room_groups(rooms, draft=draft):
        for text in headings:
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.keep_with_next = True
            paragraph.add_run(text).bold = True
        for index, line in enumerate(lines):
            paragraph = document.add_paragraph(line)
            paragraph.paragraph_format.keep_with_next = index < len(lines) - 1

    if not document.paragraphs:
        document.add_paragraph('В плане пока нет назначенных коек.' if draft else 'Заселённых мест пока нет.')
    output = BytesIO()
    document.save(output)
    output.seek(0)
    return output


def build_current_housing_export(rooms, moment, *, draft=None):
    workbook = Workbook()
    workbook.remove(workbook.active)
    beds_by_building = {'5': [], '6': []}
    for room in _ordered_rooms(rooms):
        beds_by_building[room.dormitory.number].extend((room, bed) for bed in room.beds.all())
    bed_ids = [bed.pk for beds in beds_by_building.values() for _, bed in beds]
    prepared = set() if draft else active_prepared_bed_ids(bed_ids=bed_ids, moment=moment)
    reserved = set() if draft else active_reserved_bed_ids(bed_ids=bed_ids)
    for building, beds in beds_by_building.items():
        sheet = workbook.create_sheet(f'КИС-{building}')
        sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(COLUMNS))
        heading = getattr(draft, 'layout_title', '') or (
            f'План заезда {draft.arrival_from:%d.%m.%Y}–{draft.arrival_until:%d.%m.%Y}' if draft
            else f'Текущее расселение на {business_localtime(moment):%d.%m.%Y %H:%M} (Владивосток)'
        )
        sheet['A1'] = f'КИС-{building} · {heading}'
        sheet['A1'].font = Font(bold=True, size=13)
        sheet.row_dimensions[1].height = 24
        sheet.append([label for label, _ in COLUMNS])
        for index, (_, width) in enumerate(COLUMNS, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
            sheet.cell(2, index).font = Font(bold=True, color='FFFFFF')
            sheet.cell(2, index).fill = PatternFill('solid', fgColor='244A5A')
        sheet.row_dimensions[2].height = 24

        for room, bed in beds:
            planned = getattr(bed.prepared_map_bed, 'active_occupancy', None) if draft else None
            occupancy = None if draft else bed.active_occupancy
            if planned:
                status = 'Запланировано'
            elif occupancy:
                status = 'На продлении' if bed.on_extension else 'Занято'
            elif room.transfer_status != PhysicalRoom.TransferStatus.TRANSFERRED:
                status = 'Недоступно'
            elif bed.pk in prepared:
                status = 'Подготовлено'
            elif bed.pk in reserved:
                status = 'В резерве'
            else:
                status = 'Свободно'
            row = [room.floor, room.number, f'{bed.get_block_display()}-{bed.position}', status]
            if planned:
                row.extend((bed.prepared_map_bed.occupant_name, bed.prepared_map_bed.shift_label))
            elif occupancy:
                start, end = occupancy_interval(occupancy)
                row.extend((
                    bed.occupant_name, bed.shift_label, bed.work_label,
                    business_localtime(start).replace(tzinfo=None),
                    business_localtime(end).replace(tzinfo=None) if end else None,
                    bed.assignment_type_label,
                ))
            sheet.append(row)
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
            if occupancy:
                for col in (8, 9):
                    sheet.cell(sheet.max_row, col).number_format = 'dd.mm.yyyy hh:mm'

        sheet.freeze_panes = 'D3'
        sheet.auto_filter.ref = f'A2:{get_column_letter(len(COLUMNS))}{sheet.max_row}'

    output = BytesIO()
    workbook.save(output)
    workbook.close()
    output.seek(0)
    return output

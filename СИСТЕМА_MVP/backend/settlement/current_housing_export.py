import re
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


def _watch_file_label(label):
    """Use the same short watch label as the map, e.g. «Вахта №2 · Косарев»."""
    watch, _, surname = label.partition(' · ')
    if not surname or surname == 'вакансия':
        return watch
    if surname.isalpha():
        lower = surname.casefold()
        if lower.endswith(('ов', 'ев', 'ёв', 'ин', 'ын')):
            return f'Вахта {surname}а'
        if lower.endswith(('ова', 'ева', 'ёва', 'ина', 'ына')):
            return f'Вахта {surname[:-1]}ой'
        if lower.endswith(('ский', 'цкий')):
            return f'Вахта {surname[:-2]}ого'
        if lower.endswith(('ская', 'цкая')):
            return f'Вахта {surname[:-2]}ой'
    # Keep unfamiliar surnames as entered, without Windows path or control characters.
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '-', label)


def housing_export_filename(context, mode, moment):
    key = 'next_label' if mode in ('next', 'return') else 'current_label'
    watch = _watch_file_label(context[key])
    if mode == 'next':
        title = f"расселение на заезд {context['export'].arrival_from:%Y-%m-%d}"
    elif mode == 'return':
        title = 'прежние места'
    elif mode == 'watch':
        title = 'план расселения'
    else:
        title = f'текущее расселение {business_localtime(moment):%Y-%m-%d}'
    return f'{watch} — {title}' if watch else title.capitalize()


def _ordered_rooms(rooms):
    return sorted(rooms, key=lambda room: (room.dormitory.number, room.floor, room.number))


def _building_name(dormitory):
    return f'КИС-{dormitory.number}' if dormitory.kind == Dormitory.Kind.OWN else str(dormitory)


def attach_current_plan(rooms, board):
    """Как на карте, реальное проживание имеет приоритет и по человеку, и по месту."""
    taken = {
        ('employee', stay.resident.employee_id) if stay.resident.employee_id else ('external', stay.resident_id)
        for room in rooms for bed in room.beds.all() for stay in bed.active_occupancies
    }
    for room in rooms:
        if room.transfer_status != PhysicalRoom.TransferStatus.TRANSFERRED:
            continue
        for bed in room.beds.all():
            if board.beds.get(bed.stable_id, {}).get('watch_stay'):
                continue
            place = bed.prepared_map_bed
            if bed.active_occupancies or not getattr(place, 'active_occupancy', None):
                continue
            key = ('external', place.external_id) if place.external_id else (
                'employee', place.active_occupancy.resident.employee_id,
            )
            if key not in taken:
                bed.current_plan_place = place
                taken.add(key)


def _planned_place(bed, draft):
    if draft:
        place = bed.prepared_map_bed
        return place if getattr(place, 'active_occupancy', None) else None
    return getattr(bed, 'current_plan_place', None)


def _empty_room_label(room, draft):
    if room.transfer_status != PhysicalRoom.TransferStatus.TRANSFERRED:
        return 'Недоступно'
    if not room.beds.all():
        return 'Койки не заведены'
    return 'Нет назначений' if draft else 'Нет жильцов'


def _housing_room_groups(rooms, *, draft, include_empty):
    previous_building = None
    # Такой отступ сохраняется при вставке простого текста в мессенджер.
    gap = '\u00a0' * 8 + ' '
    for room in _ordered_rooms(rooms):
        lines = []
        for bed in room.beds.all():
            place = _planned_place(bed, draft) if draft or include_empty else None
            if place:
                name = place.occupant_name
            elif not draft and bed.active_occupancies:
                name = bed.active_occupancies[0].resident.display_name
            else:
                continue
            name = ' '.join(name.split())
            if name:
                suffix = ' (план)' if place and not draft else ''
                lines.append(f'{bed.get_block_display()}-{bed.position}{gap}{name}{suffix}')
        if not lines:
            if not include_empty:
                continue
            lines.append(_empty_room_label(room, draft))
        dormitory = room.dormitory
        headings = []
        if dormitory.number != previous_building:
            headings.append(_building_name(dormitory))
            previous_building = dormitory.number
        headings.append(f'КОМНАТА № {room.number}')
        yield headings, lines


def build_housing_list_text(rooms, *, draft=None):
    result = []
    for headings, lines in _housing_room_groups(rooms, draft=draft, include_empty=False):
        result.extend(headings)
        result.extend(lines)
    return '\n'.join(result)


def build_housing_word_export(rooms, *, draft=None):
    """Все комнаты выбранной карты, по одному абзацу на строку."""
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

    for headings, lines in _housing_room_groups(rooms, draft=draft, include_empty=True):
        for text in headings:
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.keep_with_next = True
            paragraph.add_run(text).bold = True
        for index, line in enumerate(lines):
            paragraph = document.add_paragraph(line)
            paragraph.paragraph_format.keep_with_next = index < len(lines) - 1

    if not document.paragraphs:
        document.add_paragraph('В жилфонде нет комнат.')
    output = BytesIO()
    document.save(output)
    output.seek(0)
    return output


def build_current_housing_export(rooms, moment, *, draft=None):
    workbook = Workbook()
    workbook.remove(workbook.active)
    beds_by_building = {}
    for room in _ordered_rooms(rooms):
        rows = beds_by_building.setdefault(_building_name(room.dormitory), [])
        rows.extend((room, bed) for bed in room.beds.all() or (None,))
    if not beds_by_building:
        beds_by_building['В жилфонде нет комнат'] = []
    bed_ids = [bed.pk for beds in beds_by_building.values() for _, bed in beds if bed is not None]
    prepared = set() if draft else active_prepared_bed_ids(bed_ids=bed_ids, moment=moment)
    reserved = set() if draft else active_reserved_bed_ids(bed_ids=bed_ids)
    for building, beds in beds_by_building.items():
        sheet = workbook.create_sheet(re.sub(r'[\\/*?:\[\]]', '-', building)[:31])
        sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(COLUMNS))
        heading = getattr(draft, 'layout_title', '') or (
            f'План заезда {draft.arrival_from:%d.%m.%Y}–{draft.arrival_until:%d.%m.%Y}' if draft
            else f'Текущее расселение на {business_localtime(moment):%d.%m.%Y %H:%M} (Владивосток)'
        )
        sheet['A1'] = f'{building} · {heading}'
        sheet['A1'].font = Font(bold=True, size=13)
        sheet.row_dimensions[1].height = 24
        sheet.append([label for label, _ in COLUMNS])
        for index, (_, width) in enumerate(COLUMNS, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
            sheet.cell(2, index).font = Font(bold=True, color='FFFFFF')
            sheet.cell(2, index).fill = PatternFill('solid', fgColor='244A5A')
        sheet.row_dimensions[2].height = 24

        for room, bed in beds:
            if bed is None:
                sheet.append([room.floor, room.number, None, _empty_room_label(room, draft)])
                continue
            planned = _planned_place(bed, draft)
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
                row.extend((planned.occupant_name, planned.shift_label))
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

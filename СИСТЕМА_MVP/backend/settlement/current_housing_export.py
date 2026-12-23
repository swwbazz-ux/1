import re
from io import BytesIO

from docx import Document
from docx.shared import Mm, Pt, RGBColor

from core.production_time import business_localtime
from references.models import Dormitory

from .bed_availability import active_prepared_bed_ids, active_reserved_bed_ids
from .housing_abk_excel import BedRow, ExtensionPeriod, build_abk_workbook
from .intervals import occupancy_interval
from .models import PhysicalBed, PhysicalRoom
from .stay_dates import recorded_arrivals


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


def attach_current_plan(rooms, board, *, place_attribute='prepared_map_bed'):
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
            place = getattr(bed, place_attribute)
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


def _bed_label(room, bed):
    if bed.block == PhysicalBed.Block.ITR:
        block = 'А' if bed.position == 1 else 'Б'
    else:
        block = bed.get_block_display()
    return f'{room.number:02d}{block}-{bed.position}'


def _extension_periods(listed, cases=None):
    periods = {
        employee: ExtensionPeriod(case.extension_start, case.extension_end)
        for employee, case in (cases or {}).items()
    }
    for row in listed:
        employee = row['person']['id']
        if row['ends_on'] or employee not in periods:
            periods[employee] = ExtensionPeriod(row['starts_on'], row['ends_on'])
    return periods


def _plan_row(place, extensions, *, carried=False, selected=False, unconfirmed=False):
    if not getattr(place, 'active_occupancy', None):
        return BedRow(status='Свободно')
    employee = place.active_occupancy.resident.employee_id
    extension = extensions.get(employee)
    status = 'Прежнее место' if carried else 'Запланировано'
    return BedRow(
        status=status, name=place.occupant_name, personnel=place.personnel_number,
        shift={'День': 'день', 'Ночь': 'ночь'}.get(place.shift_label, ''),
        equipment=place.tooltip_work_label.removeprefix('По плану: ') if employee else '',
        position=place.position_label, organization=place.organization or 'Копперс',
        starts=extension.starts if selected and extension else None,
        ends=extension.ends if selected and extension else None,
        comment=status if selected and (carried or unconfirmed) else '', extension=extension,
    )


def _current_row(bed, extensions, *, selected, prepared, reserved, arrivals):
    if bed.active_occupancy:
        stay = bed.active_occupancy
        resident = stay.resident
        extension = extensions.get(resident.employee_id)
        start, end = occupancy_interval(stay)
        through = extension.ends if extension else None
        ends = business_localtime(end).replace(tzinfo=None) if end else through
        return BedRow(
            status='Занято', name=bed.occupant_name,
            shift={'День': 'день', 'Ночь': 'ночь'}.get(bed.shift_label, ''),
            equipment=bed.work_label if bed.work_caption == 'Техника' and bed.work_label != 'Не указано' else '',
            position=bed.position_label if resident.employee_id else resident.position_title,
            organization=resident.organization or 'Копперс',
            starts=business_localtime(arrivals.get(stay.pk, start)).replace(tzinfo=None) if selected else None,
            ends=ends if selected else None, personnel=bed.personnel_number,
            assignment=bed.assignment_type_label, extension=extension,
        )
    if plan := _planned_place(bed, None):
        return _plan_row(plan, extensions, selected=selected, unconfirmed=True)
    if bed.pk in prepared:
        return BedRow(status='Подготовлено', comment='Подготовлено')
    if bed.pk in reserved:
        return BedRow(status='В резерве', comment='В резерве')
    return BedRow(status='Свободно')


def build_current_housing_export(rooms, moment, *, context, mode, active_listed, draft_listed, cases):
    future_selected = mode in ('next', 'return')
    active, draft = context['active'], context['draft']
    future = draft or context['returning']
    # Watch 2 stays above watch 1. Activation changes which row is current,
    # while choosing a download tab only selects the dates, counts and import rows.
    current_seat = active.incoming_watch_seat if active else draft.outgoing_watch_seat if draft else ''
    future_first = current_seat == 'a' or (not current_seat and future is not None and future.incoming_watch_seat == 'b')
    watches = (context['current_label'] or 'Текущее расселение', context['next_label'] or 'Нет второй вахты')
    if future_first:
        watches = watches[::-1]
    current_index = 1 if future_first else 0
    selected = 1 - current_index if future_selected else current_index
    bed_ids = [bed.pk for room in rooms for bed in room.beds.all()]
    arrivals = {} if future_selected or mode == 'watch' else recorded_arrivals(
        bed.active_occupancy for room in rooms for bed in room.beds.all()
    )
    prepared = active_prepared_bed_ids(bed_ids=bed_ids, moment=moment)
    reserved = active_reserved_bed_ids(bed_ids=bed_ids)
    # A person can also have a permanent place on the other watch. Never share its extension flag.
    active_extensions = _extension_periods(active_listed, cases)
    draft_extensions = _extension_periods(draft_listed)
    buildings = {}
    transferred = PhysicalRoom.TransferStatus.TRANSFERRED
    for room in sorted(rooms, key=lambda r: (r.dormitory.number, r.transfer_status != transferred, r.number)):
        building = _building_name(room.dormitory)
        if room.dormitory.kind == Dormitory.Kind.OWN:
            building = f'КИС {room.dormitory.number}'
        unavailable = room.transfer_status != transferred
        rows = []
        for bed in room.beds.all():
            if unavailable:
                current = incoming = BedRow(status='Недоступно', comment='Недоступно')
            else:
                if mode == 'watch':
                    current = _plan_row(bed.prepared_map_bed, active_extensions, selected=True)
                else:
                    current = _current_row(bed, active_extensions, selected=not future_selected,
                                           prepared=prepared, reserved=reserved, arrivals=arrivals)
                if future and (draft or future.beds):
                    place = bed.prepared_map_bed if future_selected else bed.other_watch_place
                    incoming = _plan_row(place, draft_extensions, selected=future_selected, carried=not draft)
                else:
                    incoming = BedRow()
            rows.append((_bed_label(room, bed), (incoming, current) if future_first else (current, incoming)))
        if not rows:
            empty = _empty_room_label(room, None)
            rows.append((None, (BedRow(status=empty, comment=empty),) * 2))
        buildings.setdefault(building, []).append((room.number, room.floor, unavailable, rows))
    return build_abk_workbook(
        buildings or {'В жилфонде нет комнат': []}, watches=watches, selected=selected,
        current_index=current_index, title=housing_export_filename(context, mode, moment),
    )

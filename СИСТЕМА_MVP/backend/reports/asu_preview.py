"""Просмотр Excel из АСУ ГТК без записи рейсов и изменения сменных отчётов."""
from datetime import date, datetime, time
from io import BytesIO
from pathlib import PurePath

from django.core.exceptions import ValidationError
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from rotations.arrival_roster_parser import validate_xlsx_archive


MAX_BYTES = 10 * 1024 * 1024
MAX_SHEETS = 20
MAX_ROWS = 100_000
MAX_CELLS = 2_000_000
PREVIEW_ROWS = 12
PREVIEW_COLUMNS = 24


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.strftime('%d.%m.%Y %H:%M:%S')
    if isinstance(value, date):
        return value.strftime('%d.%m.%Y')
    if isinstance(value, time):
        return value.strftime('%H:%M:%S')
    text = str(value).strip()
    return text if len(text) <= 160 else text[:159] + '…'


def _preview_sheets(book):
    sheets = []
    remaining = MAX_CELLS
    visible = [sheet for sheet in book.worksheets if sheet.sheet_state == 'visible']
    if len(visible) > MAX_SHEETS:
        raise ValidationError(f'В книге больше {MAX_SHEETS} листов. Оставьте только нужные для отчёта.')
    for sheet in visible:
        # В некоторых выгрузках размеры листа включают все отформатированные
        # пустые строки или, наоборот, ограничены первой ячейкой.
        sheet.reset_dimensions()
        columns = set()
        sample = []
        count = 0
        for number, row in enumerate(sheet.iter_rows(values_only=True), 1):
            remaining -= max(1, len(row))
            if number > MAX_ROWS or remaining < 0:
                raise ValidationError('Слишком большая таблица. Выгрузите более короткий период.')
            filled = [i for i, value in enumerate(row) if value is not None and str(value).strip()]
            if not filled:
                continue
            count += 1
            columns.update(filled)
            if count <= PREVIEW_ROWS:
                sample.append((number, {i: _cell(row[i]) for i in filled[:PREVIEW_COLUMNS]}))
        if not count:
            continue
        indices = sorted(columns)[:PREVIEW_COLUMNS]
        sheets.append({
            'name': sheet.title,
            'row_count': count,
            'column_count': len(columns),
            'columns': [get_column_letter(i + 1) for i in indices],
            'rows': [
                {'number': number, 'values': [cells.get(i, '') for i in indices]}
                for number, cells in sample
            ],
        })
    if not sheets:
        raise ValidationError('На видимых листах нет заполненных ячеек. Проверьте выгрузку.')
    return sheets


def preview_asu_workbook(upload):
    if PurePath(upload.name).suffix.casefold() != '.xlsx':
        raise ValidationError('Сохраните выгрузку в Excel как .xlsx и выберите её снова.')
    if not upload.size or upload.size > MAX_BYTES:
        raise ValidationError('Выберите непустой файл .xlsx размером до 10 МБ.')
    payload = upload.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise ValidationError('Размер выгрузки превышает 10 МБ.')
    try:
        validate_xlsx_archive(payload)
        # Берём сохранённые значения формул. Не выполняем формулы и не читаем внешние книги.
        book = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
        try:
            return _preview_sheets(book)
        finally:
            book.close()
    except ValidationError:
        raise
    except Exception as error:
        # ZIP, XML и openpyxl по-разному сигнализируют о повреждённых книгах.
        raise ValidationError('Не удалось прочитать книгу. Пересохраните файл в Excel в формате .xlsx.') from error

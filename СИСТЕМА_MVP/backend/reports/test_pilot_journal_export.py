from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace

from django.test import SimpleTestCase
from openpyxl import load_workbook

from .pilot_journal_export import journal_workbook_response


class PilotJournalExportTests(SimpleTestCase):
    def test_completed_shift_without_conclusion_stays_visible(self):
        work_date = date(2026, 12, 4)
        facts = [{'name': '', 'text': 'Нет записи о смене.'}]
        common = {
            'phase': 'finished',
            'master': facts, 'dispatcher': facts,
            'master_evidence': {'code': 'unknown', 'label': 'Нет записи о смене'},
            'dispatcher_evidence': {'code': 'unknown', 'label': 'Нет записи о смене'},
            'driver_count': None, 'excavator_count': None, 'has_complaints': False,
        }
        entry = SimpleNamespace(
            master_note='Получено пояснение о связи', dispatcher_note='', complaints='Запрошено уточнение',
            measures='Передана заявка', conclusion='Ожидается ответ',
        )
        slots = [
            dict(common, label='День', entry=entry, driver_count=0, excavator_count=0, has_complaints=True,
                 interventions=['09:27 · Администратор · Самосвал возвращён в гараж']),
            dict(common, label='Ночь', entry=None),
        ]
        response = journal_workbook_response(
            [{'date': work_date, 'slots': slots}], work_date, work_date, datetime(2026, 12, 5, 8),
        )
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertIn('Пояснение — Получено пояснение о связи', sheet['B8'].value)
        self.assertEqual(sheet['B8'].value.count('Нет записи о смене'), 2)
        self.assertNotIn('Жалоб нет', sheet['D8'].value)
        self.assertIn('Водители — 0', sheet['D8'].value)
        self.assertEqual(sheet['E7'].value, 'Что ответственный сделал за мастера или диспетчера')
        self.assertEqual(sheet['E8'].value, 'День. 09:27 · Администратор · Самосвал возвращён в гараж\n'
                                            'Меры — Передана заявка')
        self.assertEqual(sheet['F7'].value, 'Итог смены')
        self.assertEqual(sheet['F8'].value, 'День. Ожидается ответ\nНочь. Итог не внесён')
        self.assertEqual(sheet.max_column, 6)
        self.assertEqual(sheet.column_dimensions['E'].width, 58)

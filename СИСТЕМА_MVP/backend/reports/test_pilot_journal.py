from datetime import date, datetime, timedelta
from io import BytesIO
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse
from openpyxl import load_workbook

from assignments.tablet_usage import TABLET_INTERACTION
from core.production_time import BUSINESS_TIME_ZONE
from shifts.models import EmployeeShift
from trips.models import DispatcherActionLog, DispatcherActionType, DispatcherDutyTracking, DispatcherDutyWindow
from users.models import Employee, EmployeeAccess, Role

from .models import PilotJournalEntry, PilotJournalShare


class PilotJournalTests(TestCase):
    at = datetime(2026, 12, 6, 11, tzinfo=BUSINESS_TIME_ZONE)
    night = datetime(2026, 12, 5, 19, 3, tzinfo=BUSINESS_TIME_ZONE)
    work_date = date(2026, 12, 5)
    period = {'date_from': '2026-12-05', 'date_to': '2026-12-06'}

    @classmethod
    def setUpTestData(cls):
        def access(code, name):
            role, _ = Role.objects.get_or_create(code=code, defaults={'name': code})
            employee = Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE)
            return EmployeeAccess.objects.create(employee=employee, role=role, access_code='333333',
                                                 status=EmployeeAccess.Status.ACTIVATED)

        cls.manager = access('manager', 'Руководитель журнала')
        cls.dispatcher = access('dispatcher', 'Иванов Диспетчер')
        cls.master = access('mining_master', 'Петров Горный Мастер')
        DispatcherDutyTracking.objects.update_or_create(pk=1, defaults={'started_at': cls.night - timedelta(days=1)})
        dispatcher_shift = EmployeeShift.objects.create(
            employee=cls.dispatcher.employee, workplace_code='dispatcher', shift_type='night',
            opened_at=cls.night, closed_at=cls.night + timedelta(hours=12),
        )
        log = DispatcherActionLog.objects.create(
            actor=cls.dispatcher.employee, actor_role_code='dispatcher', duty_shift=dispatcher_shift,
            action_type=DispatcherActionType.CANCEL_ASSIGNMENT, target_summary='Внутренняя операция',
        )
        DispatcherActionLog.objects.filter(pk=log.pk).update(created_at=cls.night + timedelta(hours=6))
        master_shift = EmployeeShift.objects.create(
            employee=cls.master.employee, workplace_code='mining_master', shift_type='night', opened_at=cls.night,
            closed_at=cls.night + timedelta(hours=12), is_service_closed=True,
        )
        after_midnight = cls.night + timedelta(hours=6)
        DispatcherDutyWindow.objects.create(
            shift=master_shift, window_id=TABLET_INTERACTION, session_digest='test-tablet',
            state=DispatcherDutyWindow.State.VISIBLE, started_at=after_midnight, last_seen_at=after_midnight,
            last_sequence=1,
        )

    def setUp(self):
        self.patcher = patch('reports.pilot_journal.timezone.now', return_value=self.at)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.authorize(self.client, self.manager)
        self.journal_url = reverse('management_pilot_journal', query=self.period)
        self.edit_url = reverse('management_pilot_journal_edit',
                                kwargs={'day': '2026-12-05', 'shift': 'night'}, query=self.period)

    def authorize(self, client, access):
        session = client.session
        session['employee_access_id'] = access.pk
        session.save()

    def save_entry(self):
        return self.client.post(self.edit_url, {
            'revision': 0, 'driver_count': 2, 'excavator_count': 0,
            'complaints': 'Внутренний текст жалобы — Иванов',
            'master_note': 'Отмечен пропуск передачи расстановки',
            'conclusion': '=HYPERLINK("https://example.test")',
        })

    def test_snapshot_requires_current_preview_and_replaying_post_does_not_duplicate_link(self):
        url = reverse('management_pilot_journal_share', query=self.period)
        page = self.client.get(url)
        data = {'preview': page.context['preview'], 'request_id': page.context['request_id'],
                'duration': 7, 'summary': 'Комментарий к снимку'}
        self.assertEqual(self.save_entry().status_code, 302)
        conflict = self.client.post(url, data)
        self.assertContains(conflict, 'Журнал изменился', status_code=409)
        self.assertContains(conflict, data['summary'], status_code=409)
        self.assertFalse(PilotJournalShare.objects.exists())
        data['preview'] = conflict.context['preview']
        created = self.client.post(url, data)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(Client().get(created.context['shared_url']).status_code, 200)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(PilotJournalShare.objects.count(), 1)

    def test_journal_uses_the_production_night_and_excel_exports_literal_text(self):
        self.assertEqual(self.save_entry().status_code, 302)
        page = self.client.get(self.journal_url)
        self.assertContains(page, 'Горные мастера')
        self.assertContains(page, '19:03')
        self.assertContains(page, 'Служебное закрытие 07:03')
        self.assertContains(page, 'Операций в пульте — 1')
        self.assertNotContains(page, 'Недостаточно данных')
        self.assertNotContains(page, '<details class="pilot-evidence">')
        self.assertContains(page, 'Открытие смены не зафиксировано')
        self.assertContains(page, 'Открытие смены пока не зафиксировано')
        self.assertContains(page, 'Минут с действиями на планшете: 1.')
        self.assertContains(page, 'Диспетчера')
        self.assertContains(page, 'Мастера')
        self.assertContains(page, 'Экскаваторщики — 0')
        self.assertContains(page, 'Отмечен пропуск передачи расстановки')
        day = next(row for row in page.context['days'] if row['date'] == self.work_date)
        self.assertEqual(day['slots'][1]['dispatcher'][0]['name'], 'Иванов Диспетчер')
        xlsx = self.client.get(reverse('management_pilot_journal_export', query=self.period))
        workbook = load_workbook(BytesIO(xlsx.content))
        self.assertEqual(workbook.sheetnames, ['Журнал испытаний'])
        self.assertEqual(workbook.active.max_row, 9)
        self.assertEqual(workbook.active['A3'].value, 'Журнал опытной эксплуатации')
        self.assertEqual(workbook.active.freeze_panes, 'B8')
        self.assertEqual(workbook.active.print_title_rows, '$7:$7')
        self.assertEqual(workbook.active['A9'].value.date(), self.work_date)
        self.assertIn('Жалобы', workbook.active['D7'].value)
        self.assertIn('Минут с действиями на планшете: 1.', workbook.active['B9'].value)
        self.assertIn('Открытие смены не зафиксировано', workbook.active['B9'].value)
        self.assertIn('Служебное закрытие 07:03', workbook.active['B9'].value)
        self.assertIn('Экскаваторщики — 0', workbook.active['D9'].value)
        self.assertIn('=HYPERLINK', workbook.active['F9'].value)
        self.assertEqual(workbook.active['F9'].data_type, 's')

    def test_period_summary_counts_finished_shifts_and_identifies_an_unwritten_conclusion(self):
        self.save_entry()
        page = self.client.get(self.journal_url)
        self.assertEqual(page.context['summary'], {
            'finished': 2, 'master': 1, 'dispatcher': 1, 'measures': 0, 'conclusions': 1,
            'interventions': 0, 'master_unrecorded': 1, 'dispatcher_unrecorded': 1,
            'master_opening': 0, 'dispatcher_opening': 0,
        })
        self.assertEqual(page.context['latest_brief']['entry'].shift_type, 'night')
        archived = next(day for day in page.context['days'] if day['date'] == self.work_date)
        self.assertIn('/day/', archived['edit_url'])
        self.assertContains(page, 'Итог не внесён')
        self.assertContains(page, 'Смена идёт')
        self.assertContains(page, 'Смена предстоит')

    def test_latest_shift_with_measures_is_visible_before_its_conclusion(self):
        self.save_entry()
        url = reverse('management_pilot_journal_edit', kwargs={'day': '2026-12-06', 'shift': 'day'})
        self.client.post(url, {'revision': 0, 'measures': 'Запросил расстановку у мастера'})
        for query in (self.period, {'date_from': '2026-12-06', 'date_to': '2026-12-06'}):
            page = self.client.get(reverse('management_pilot_journal', query=query))
            brief = page.context['latest_brief']
            self.assertEqual(brief['entry'].measures, 'Запросил расстановку у мастера')
            self.assertEqual(brief['entry'].conclusion, '')
            self.assertContains(page, 'Итог ещё не внесён.')

    def test_journal_defaults_to_the_same_dates_as_the_live_link(self):
        setup = reverse('management_pilot_journal_share')
        self.client.post(setup, {'action': 'enable_live'})
        url = self.client.get(setup).context['live_url']
        with patch('reports.pilot_journal.timezone.now', return_value=self.at + timedelta(days=10)):
            guest = Client().get(url)
            manager = self.client.get(reverse('management_pilot_journal'))
            daily = self.client.get(reverse('management_pilot_journal_daily'))
            from_report = self.client.get(daily.context['journal_url'])
        for page in (manager, from_report):
            self.assertEqual(page.context['period'], {'date_from': date(2026, 12, 4), 'date_to': date(2026, 12, 16)})
            self.assertEqual(page.context['summary'], guest.context['summary'])
            self.assertContains(page, 'Весь период')

    def test_edit_opens_current_night_or_first_unfinished_archived_entry(self):
        self.client.post(reverse('management_pilot_journal_edit',
                                 kwargs={'day': '2026-12-05', 'shift': 'day'}), {
            'revision': 0, 'conclusion': 'Дневная проверка завершена',
        })
        during_night = self.at.replace(hour=1)
        with patch('reports.pilot_journal.timezone.now', return_value=during_night):
            page = self.client.get(self.journal_url)
            self.assertEqual(page.context['summary']['finished'], 1)
            day = next(row for row in page.context['days'] if row['date'] == self.work_date)
            self.assertIn('/night/', day['edit_url'])
        day = next(row for row in self.client.get(self.journal_url).context['days'] if row['date'] == self.work_date)
        self.assertIn('/night/', day['edit_url'])

    def test_daily_memo_includes_both_shifts_and_returns_after_edit(self):
        self.save_entry()
        url = reverse('management_pilot_journal_daily', query={'day': '2026-12-05'})
        page = self.client.get(url)
        self.assertContains(page, 'Доклад о ходе испытаний')
        self.assertContains(page, 'Последняя в 01:03 — изменение расстановки.')
        self.assertContains(page, 'Ночная смена')
        self.assertContains(page, 'Отмечен пропуск передачи расстановки')
        self.assertContains(page, 'Водители — 2.')
        self.assertContains(page, 'Экскаваторщики — 0.')
        self.assertContains(page, 'Итог, меры и сведения о жалобах пока не внесены.')
        night_edit = page.context['slots'][1]['edit_url']
        self.assertContains(self.client.get(night_edit), 'К докладу')
        self.assertRedirects(self.client.post(night_edit, {'revision': 1, 'measures': 'Запросил пояснения'}), url)
        self.assertContains(self.client.get(url), 'Запросил пояснения')
        self.assertEqual(self.client.get(reverse('management_pilot_journal_daily', query={'day': '2027-03-01'})).status_code, 400)
        self.assertEqual(Client().get(url).status_code, 302)

    def test_daily_navigation_respects_trial_dates_and_shift_state(self):
        url = reverse('management_pilot_journal_daily')
        first = self.client.get(url, {'day': '2026-12-04'})
        self.assertIsNone(first.context['previous_day'])
        self.assertEqual(first.context['next_day'], date(2026, 12, 5))
        self.assertTrue(first.context['today_link'])

        current = self.client.get(url)
        self.assertFalse(current.context['today_link'])
        self.assertContains(current, 'Заполнить итог дневной смены')
        self.assertNotContains(current, 'Заполнить итог ночной смены')
        self.assertContains(current, 'Смена предстоит.')
        self.save_entry()
        recorded = self.client.get(url, {'day': '2026-12-05'})
        self.assertContains(recorded, 'Изменить итог ночной смены')
        journal = self.client.get(recorded.context['journal_url'])
        self.assertEqual(journal.context['selected_date'], self.work_date)

        last = self.client.get(url, {'day': '2027-02-28'})
        self.assertEqual(last.context['previous_day'], date(2027, 2, 27))
        self.assertIsNone(last.context['next_day'])

    def test_long_excel_notes_remain_printable_without_adding_rows_to_the_table(self):
        for kind, marker in [('day', 'КОНЕЦДНЕВНОЙЗАПИСИ'), ('night', 'КОНЕЦНОЧНОЙЗАПИСИ')]:
            PilotJournalEntry.objects.create(
                work_date=self.work_date, shift_type=kind, driver_count=2, excavator_count=0,
                complaints='Длинный текст проверенной жалобы. ' * 25 + marker,
                updated_at=self.at, updated_by=self.manager.employee,
            )
        page = self.client.get(self.journal_url)
        self.assertContains(page, 'class="pilot-day-group pilot-long-row"')
        self.assertContains(page, 'rowspan="2" class="pilot-date-cell"')
        self.assertContains(page, 'class="pilot-shift-row pilot-night-row"')
        response = self.client.get(reverse('management_pilot_journal_export', query=self.period))
        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook.active
        self.assertEqual(len(workbook.worksheets), 1)
        self.assertEqual(sheet.auto_filter.ref, 'A7:F9')
        self.assertIn('Полный текст — примечание 1', sheet['D9'].value)
        self.assertTrue(sheet['D9'].hyperlink.location.endswith('!A12'))
        full = '\n'.join(str(row[0]) for row in sheet.iter_rows(min_row=12, values_only=True))
        self.assertIn('КОНЕЦДНЕВНОЙЗАПИСИ', full)
        self.assertIn('КОНЕЦНОЧНОЙЗАПИСИ', full)

    def test_many_interventions_and_measures_stay_together_across_midnight(self):
        PilotJournalEntry.objects.create(
            work_date=self.work_date, shift_type='night', measures='Связался с диспетчером',
            updated_at=self.at, updated_by=self.manager.employee,
        )
        for index in range(37):
            source = 'Пульт горного диспетчера' if index < 32 else 'Пульт горного мастера'
            row = DispatcherActionLog.objects.create(
                actor=self.manager.employee, actor_role_code='manager', duty_detail=f'{source} · Гараж',
                action_type=DispatcherActionType.CANCEL_ASSIGNMENT, target_summary=f'Самосвал № {index + 1}',
                reason=f'Основание{index:02}',
            )
            DispatcherActionLog.objects.filter(pk=row.pk).update(created_at=self.night + timedelta(minutes=index * 10))
        page = self.client.get(self.journal_url)
        self.assertContains(page, 'role="columnheader"', count=7)
        self.assertContains(page, 'Все операции (37)', count=1)
        self.assertContains(page, 'Пульт диспетчера — 32 · Пульт мастера — 5')
        self.assertContains(page, '19:03–01:03')
        self.assertContains(page, 'Последняя операция · Самосвал № 37')
        self.assertContains(page, 'id="pilot-work-2026-12-05-night"', count=1)
        self.assertContains(page, '<li data-pilot-intervention>', count=37)
        self.assertContains(page, 'Основание36', count=1)
        self.assertNotContains(page, 'pilot-day-group pilot-long-row')
        self.assertEqual(page.context['summary']['interventions'], 1)

        response = self.client.get(reverse('management_pilot_journal_export', query=self.period))
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertIn('Ночь. Операций — 37 · 19:03–01:03', sheet['E9'].value)
        self.assertIn('Меры — Связался с диспетчером', sheet['E9'].value)
        self.assertTrue(sheet['E9'].hyperlink.location.endswith('!A12'))
        self.assertLess(sheet.row_dimensions[9].height, 200)
        full = '\n'.join(str(row[0]) for row in sheet.iter_rows(min_row=12, values_only=True))
        self.assertIn('Связался с диспетчером', full)
        for index in range(37):
            self.assertEqual(full.count(f'Основание{index:02}'), 1)

    def test_long_manual_measures_have_private_details_until_publication(self):
        text = 'Проверили расстановку. ' * 14 + 'Связались с водителем.'
        record = PilotJournalEntry.objects.create(
            work_date=self.work_date, shift_type='day', measures=text,
            updated_at=self.at, updated_by=self.manager.employee,
        )
        setup = reverse('management_pilot_journal_share', query=self.period)
        self.client.post(setup, {'action': 'enable_live'})
        url = self.client.get(setup).context['live_url']
        guest = Client()
        identifier = 'id="pilot-work-2026-12-05-day"'
        self.assertContains(self.client.get(self.journal_url), identifier)
        private = guest.get(url)
        self.assertNotContains(private, identifier)
        self.assertNotContains(private, 'Проверили расстановку')
        record.publish_summary = True
        record.save(update_fields=['publish_summary'])
        public = guest.get(url)
        self.assertContains(public, identifier)
        self.assertContains(public, text)
        day = next(item for item in public.context['days'] if item['date'] == self.work_date)
        self.assertLessEqual(len(day['slots'][0]['measures_preview']), 100)
        self.assertFalse(day['slots'][0]['interventions'])

    def test_access_validation_and_parallel_edit(self):
        self.assertEqual(Client().get(self.journal_url).status_code, 302)
        other = Client()
        self.authorize(other, self.dispatcher)
        self.assertEqual(other.get(self.journal_url).status_code, 403)
        self.assertEqual(other.post(self.edit_url, {'revision': 0}).status_code, 403)
        csrf_client = Client(enforce_csrf_checks=True)
        self.authorize(csrf_client, self.manager)
        self.assertEqual(csrf_client.post(self.edit_url, {'revision': 0}).status_code, 403)
        self.assertEqual(self.client.post(self.edit_url, {'revision': 0, 'driver_count': -1}).status_code, 400)
        self.assertEqual(self.save_entry().status_code, 302)
        self.assertEqual(self.client.post(self.edit_url, {'revision': 0}).status_code, 409)
        self.assertEqual(self.client.post(self.edit_url, {'revision': 1, 'driver_count': 3}).status_code, 302)
        self.assertEqual(PilotJournalEntry.objects.get().driver_count, 3)
        self.assertEqual(self.client.get(reverse('management_pilot_journal_edit',
                                                kwargs={'day': '2026-12-03', 'shift': 'day'})).status_code, 404)

    def test_live_link_shows_full_journal_but_manual_text_requires_publication(self):
        day = '2026-12-05'
        daily_url = reverse('management_pilot_journal_daily', query={'day': day})
        daily_page = self.client.get(daily_url)
        self.assertContains(daily_page, 'Заполнить итог ночной смены')
        self.assertContains(daily_page, 'Ссылка на журнал')
        setup = daily_page.context['share_url']
        self.assertRedirects(self.client.post(setup, {'action': 'enable_live'}), setup)
        sharing = self.client.get(setup)
        self.assertEqual(sharing.context['back_url'], daily_url)
        url = sharing.context['live_url']

        guest = Client()
        entry_url = daily_page.context['slots'][1]['edit_url']
        fields = {
            'conclusion': 'К докладу руководителю', 'measures': 'Получено пояснение о задержке',
            'master_note': 'Пояснение мастера', 'dispatcher_note': 'Пояснение диспетчера',
            'complaints': 'Текст обращения за смену',
        }
        self.assertRedirects(self.client.post(entry_url, {'revision': 0, **fields}), daily_url)
        draft = guest.get(url)
        for value in fields.values():
            self.assertNotContains(draft, value)
        self.assertIsNone(draft.context['latest_brief'])
        self.assertEqual(draft.context['summary']['conclusions'], 0)
        self.assertEqual(draft.context['summary']['measures'], 0)
        self.assertRedirects(guest.post(entry_url, {'revision': 1}), reverse('login', query={'form': '1', 'next': entry_url}),
                             fetch_redirect_response=False)
        self.assertRedirects(self.client.post(entry_url, {'revision': 1, 'publish_summary': 'on', **fields}), daily_url)

        self.assertEqual(self.client.get(setup).context['live_url'], url)
        intervention = DispatcherActionLog.objects.create(
            actor=self.manager.employee, actor_role_code='manager',
            action_type=DispatcherActionType.CANCEL_ASSIGNMENT, target_summary='Контрольное вмешательство',
        )
        DispatcherActionLog.objects.filter(pk=intervention.pk).update(created_at=self.night + timedelta(hours=6))
        self.assertContains(self.client.get(daily_url), 'Контрольное вмешательство')
        self.assertContains(self.client.get(self.journal_url), 'Контрольное вмешательство')
        public = guest.get(url)
        for value in fields.values():
            self.assertContains(public, value)
        self.assertContains(public, '<li data-pilot-intervention>', count=1)
        self.assertContains(public, 'Контрольное вмешательство')
        self.assertContains(public, 'Что ответственный сделал за мастера или диспетчера')
        self.assertNotContains(public, 'Вмешательства ответственного')
        self.assertNotContains(public, 'Меры ответственного')
        self.assertContains(public, 'Иванов Диспетчер')
        self.assertContains(public, 'Петров Горный Мастер')
        self.assertContains(public, 'Операций в пульте — 1')
        self.assertContains(public, 'Открытие 19:03')
        self.assertContains(public, 'Служебное закрытие 07:03')
        self.assertContains(public, 'Открытие смены не зафиксировано')
        self.assertNotContains(public, 'Недостаточно данных')
        self.assertNotContains(public, '<details class="pilot-evidence">')
        self.assertContains(public, 'role="columnheader"', count=7)
        for private in ('Редактировать', 'Дополнить', '/reports/management/', '<form', 'csrfmiddlewaretoken'):
            self.assertNotContains(public, private)
        whole = self.client.get(reverse('management_pilot_journal', query={
            'date_from': '2026-12-04', 'date_to': '2026-12-06',
        }))
        self.assertEqual(public.context['summary'], whole.context['summary'])
        self.assertEqual(public.context['summary']['dispatcher'], 1)
        self.assertEqual(public.context['summary']['interventions'], 1)
        self.assertEqual(guest.post(url).status_code, 405)
        self.client.post(entry_url, {'revision': 2, **fields})
        hidden = guest.get(url)
        for value in fields.values():
            self.assertNotContains(hidden, value)
        self.assertContains(hidden, 'Контрольное вмешательство')

    def test_public_live_journal_has_one_link_and_reads_current_data_without_login(self):
        self.assertEqual(self.save_entry().status_code, 302)
        setup = reverse('management_pilot_journal_share', query=self.period)
        self.assertEqual(Client().post(setup, {'action': 'enable_live'}).status_code, 302)
        self.assertRedirects(self.client.post(setup, {'action': 'enable_live'}), setup)
        url = self.client.get(setup).context['live_url']
        self.assertRedirects(self.client.post(setup, {'action': 'enable_live'}), setup)
        self.assertEqual(self.client.get(setup).context['live_url'], url)

        guest = Client()
        page = guest.get(url)
        self.assertContains(page, 'Только просмотр')
        self.assertContains(page, '04.12.2026')
        self.assertContains(page, '06.12.2026')
        self.assertNotContains(page, '07.12.2026')
        self.assertContains(page, 'Водители — 2')
        self.assertNotContains(page, 'Внутренний текст')
        self.assertContains(page, 'Иванов Диспетчер')
        self.assertIn('no-store', page.headers['Cache-Control'])
        self.assertEqual(page.headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual(guest.post(url).status_code, 405)
        self.assertEqual(guest.get(url.rsplit('/', 2)[0] + '/' + '0' * 64 + '/').status_code, 404)

        self.assertEqual(self.client.post(self.edit_url, {'revision': 1, 'driver_count': 9}).status_code, 302)
        with patch('reports.pilot_journal.timezone.now', return_value=self.at + timedelta(days=1)):
            updated = guest.get(url)
            self.assertContains(updated, '07.12.2026')
            self.assertContains(updated, 'Водители — 9')

        link = PilotJournalShare.objects.get()
        self.assertIsNone(link.expires_at)
        revoke = reverse('management_pilot_journal_revoke', kwargs={'share_id': link.pk})
        self.assertEqual(self.client.post(revoke).status_code, 302)
        self.assertEqual(guest.get(url).status_code, 404)
        self.client.post(setup, {'action': 'enable_live'})
        self.assertNotEqual(self.client.get(setup).context['live_url'], url)
        self.assertEqual(guest.get(url).status_code, 404)

    def test_anonymous_snapshot_omits_internal_data_and_can_be_revoked(self):
        self.assertEqual(self.save_entry().status_code, 302)
        share_url = reverse('management_pilot_journal_share', query=self.period)
        preview = self.client.get(share_url)
        self.assertContains(preview, 'Предпросмотр отчёта')
        self.assertNotContains(preview, 'Иванов Диспетчер')
        response = self.client.post(share_url, {'duration': 7, 'summary': 'Текст для получателя'})
        self.assertEqual(response.status_code, 201)
        url = response.context['shared_url']
        external = Client()
        posted = external.get(url)
        self.assertContains(posted, 'Текст для получателя')
        self.assertContains(posted, 'Водители — 2')
        self.assertContains(posted, 'Минут с действиями на планшете: 1.')
        self.assertContains(posted, '05.12.2026')
        self.assertNotContains(posted, 'Внутренний текст')
        self.assertNotContains(posted, 'Иванов')
        self.assertNotContains(posted, 'Петров')
        self.assertNotContains(posted, 'Дополнить')
        self.assertNotContains(posted, 'Вмешательства ответственного')
        self.assertNotContains(posted, 'Что ответственный сделал за мастера или диспетчера')
        self.assertNotContains(posted, 'pilot-work-detail')
        self.assertNotContains(posted, 'Сергеев В. В.')
        self.assertContains(posted, 'role="columnheader"', count=5)
        self.assertEqual(posted.headers['Referrer-Policy'], 'no-referrer')
        self.assertIn('no-store', posted.headers['Cache-Control'])
        self.assertEqual(external.post(url).status_code, 405)
        self.client.post(self.edit_url, {'revision': 1, 'driver_count': 5})
        self.assertContains(external.get(url), 'Водители — 2')
        share = PilotJournalShare.objects.get()
        self.assertNotIn(url.rstrip('/').split('/')[-1], share.token_digest)
        with patch('reports.pilot_journal.timezone.now', return_value=self.at + timedelta(days=8)):
            self.assertEqual(external.get(url).status_code, 404)
        revoke = reverse('management_pilot_journal_revoke', kwargs={'share_id': share.pk})
        self.assertEqual(self.client.get(revoke).status_code, 405)
        self.assertEqual(self.client.post(revoke).status_code, 302)
        self.assertEqual(external.get(url).status_code, 404)

    def test_existing_anonymous_snapshot_shows_missing_record_without_replacing_saved_facts(self):
        setup = reverse('management_pilot_journal_share', query=self.period)
        created = self.client.post(setup, {'duration': 7})
        link = PilotJournalShare.objects.get()
        slot = link.days[0]['slots'][0]
        slot['master_evidence'] = {'code': 'unknown', 'label': 'Недостаточно данных'}
        slot['master'] = [{'text': 'Нет записи о смене.'}]
        slot['dispatcher_evidence'] = {'code': 'activity', 'label': 'Есть операции в пульте'}
        slot['dispatcher'] = [{'text': 'Открытие 07:33. Операций в журнале 8.'}]
        link.save(update_fields=['days'])
        response = Client().get(created.context['shared_url'])
        self.assertNotContains(response, 'Недостаточно данных')
        self.assertContains(response, 'Открытие смены пока не зафиксировано')
        self.assertContains(response, 'Открытие 07:33. Операций в журнале 8.')
        self.assertNotContains(response, 'Иванов')
        self.assertEqual(PilotJournalShare.objects.get().days, link.days)

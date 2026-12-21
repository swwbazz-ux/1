from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.test.html import parse_html
from django.urls import reverse
from django.utils import timezone
from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from assignments import test_deputy_arrival_roster_routing as routing_fixture
from assignments.models import CrewPlan, CrewPlanSlot, CrewPlanStatus
from core.production_time import business_localtime, production_day_bounds, production_work_date
from references.models import Dormitory, Equipment, EquipmentType
from rotations.employee_watch_profile_changes import (
    apply_employee_watch_profile_change, create_employee_watch_profile_change_draft,
)
from rotations.models import ArrivalRosterRoutingRow, ArrivalRosterVersion, EmployeeWatchProfileChange
from shifts.models import WatchPeriod
from users.models import DeputySeat, Employee, EmployeeAccess, PersonnelPosition, Role, WatchComposition, WorkSchedule
from users.schedule_watches import SCHEDULE_DESIGNATIONS

from .housing_preparation import _legacy_layout, activate_preparation, preparation_watch_people
from .housing_watch import operator_plan, watch_slots, watch_title
from .models import EmployeeBedOccupancy, HousingPreparation, PhysicalBed, PhysicalRoom, SettlementWatchTemplate, WatchHousingPlan
from .preparation_import import preparation_import_storage, preparation_queue
from .preparation_extensions import preparation_extension_storage


class HousingWatchScenario:
    fixture = routing_fixture.DeputyArrivalRosterRoutingQueueTests
    _employee = fixture._employee
    _insert = fixture._insert
    _confirmed_batch = fixture._confirmed_batch
    _routing_row = fixture._routing_row

    def seed(self, *, starts_offset=0):
        self.fixture.setUp(self)
        self.position.settlement_category = PersonnelPosition.SettlementCategory.WORKER
        self.position.save(update_fields=['settlement_category'])
        day = production_work_date()
        incoming = WatchComposition.objects.create(code='qa-next-crew', name='Следующий состав QA')
        outgoing = WatchPeriod.objects.create(
            name='Действующая QA', watch_composition=self.composition,
            starts_on=day - timedelta(days=14), ends_on=day + timedelta(days=starts_offset - 1),
        )
        self.target = WatchPeriod.objects.create(
            name='Следующая QA', watch_composition=incoming,
            starts_on=day + timedelta(days=starts_offset), ends_on=day + timedelta(days=14),
        )
        self.outgoing = outgoing
        # Prepare before the calendar changes, then exercise the handover on the day of arrival.
        self.moment = timezone.now()
        self.before = self.moment - timedelta(days=1)
        self.today = business_localtime(self.moment).date()
        self.version, self.incoming_batch = self._confirmed_batch(self.target)
        self.access = EmployeeAccess.objects.create(
            employee=self._employee('Делопроизводитель Тестовый Стенд', phone='+79007770071'),
            role=self.clerk_role, status=EmployeeAccess.Status.ACTIVATED, access_code='471862',
        )
        for seat, name, composition in [('a', 'Арбузов Тестовый Руководитель', self.composition),
                                        ('b', 'Косарев Тестовый Руководитель', incoming)]:
            deputy = self._employee(name, watch_composition=composition)
            DeputySeat.objects.update_or_create(code=seat, defaults={'employee': deputy})
            EmployeeAccess.objects.create(
                employee=deputy, role=self.deputy_role,
                status=EmployeeAccess.Status.ACTIVATED, access_code=composition.code,
            )
        self.person = self._employee(
            'Возвратов Тестовый Сотрудник', personnel_number='77001', sex='male',
            personnel_position=self.position, watch_composition=incoming,
        )
        self.unnumbered = self._employee(
            'Сверкин Тестовый Сотрудник', personnel_number='77002', sex='male',
            personnel_position=self.position, watch_composition=incoming,
        )
        old = self._employee('Выездов Тестовый Сотрудник', sex='male',
                             personnel_position=self.position, watch_composition=self.composition)
        for person in (self.person, self.unnumbered):
            route = self._routing_row(employee=person, batch=self.incoming_batch)
            ArrivalRosterRoutingRow._base_manager.filter(pk=route.pk).update(dates_snapshot={
                'arrival_on': (self.today + timedelta(days=starts_offset)).isoformat(),
                'departure_on': self.target.ends_on.isoformat(),
            })
        room = PhysicalRoom.objects.create(
            dormitory=Dormitory.objects.create(number='5'), floor=1, number=1, capacity=6,
            transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
            corridor_side='left', side_position=1, sex_restriction='male_only',
        )
        self.beds = [
            PhysicalBed.objects.create(room=room, stable_id=f'KIS5-F1-R01-A{index}', block='A', position=index)
            for index in (1, 2, 3)
        ]
        self.stay = EmployeeBedOccupancy.objects.create(
            resident=self._routing_row(employee=old).resident, physical_bed=self.beds[0],
            watch_period=outgoing, assignment_type='temporary', settled_by=self.access.employee,
            starts_at=self.before - timedelta(days=5),
        )

    def workbook(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'КИС 5'
        for col, title in {'C': 'Номер кровати', 'J': 'Ф.И.О. сотрудника', 'K': 'Смена',
                           'O': 'Дата заселения', 'P': 'Дата выезда', 'Q': 'Табельный номер'}.items():
            sheet[f'{col}2'] = title
        past = self.today - timedelta(days=30)
        for index, person in enumerate((self.person, self.unnumbered), start=1):
            row = index + 2
            sheet[f'B{row}'] = 1
            sheet[f'C{row}'] = f'01А-{index}'
            sheet[f'J{row}'] = person.full_name
            sheet[f'K{row}'] = 'Ночь'
            sheet[f'O{row}'] = past - timedelta(days=5)
            sheet[f'P{row}'] = past + timedelta(days=5)
        sheet['Q3'] = self.person.personnel_number
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        return data.getvalue()


class HousingWatchTests(TestCase, HousingWatchScenario):
    def setUp(self):
        self.seed()
        self.enterContext(self.settings(PORTAL_PRIVATE_MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()
        opened = self.client.post(reverse('settlement_clerk_shift_open'), {}, content_type='application/json')
        self.assertEqual(opened.status_code, 200, opened.content)
        acquired = self.client.post(reverse('settlement_control_acquire'))
        self.assertEqual(acquired.status_code, 200, acquired.content)

    def prepare(self):
        url = reverse('next_housing_import')
        response = self.client.post(url, {
            'action': 'preview', 'as_of': self.today - timedelta(days=30),
            'workbook': SimpleUploadedFile('qa-housing.xlsx', self.workbook()),
        }, follow=True)
        self.assertContains(response, self.person.full_name)
        response = self.client.post(url, {
            'action': 'save', 'name': 'Койки предыдущей вахты QA', 'revision': response.context['draft'].revision,
        })
        self.assertEqual(response.status_code, 302)
        # Freeze the calendar date only: the control lease still uses a real timestamp.
        with self.mock_calendar_yesterday():
            response = self.change('prepare', template=SettlementWatchTemplate.objects.get().pk, revision=0)
            self.assertContains(response, 'План подготовлен')
        return WatchHousingPlan.objects.get()

    def mock_calendar_yesterday(self):
        from unittest.mock import patch
        return patch('settlement.housing_watch.production_work_date', return_value=production_work_date(self.before))

    def change(self, action, **payload):
        return self.client.post(reverse('settlement_housing_watch_change'), {
            'action': action, 'period': self.target.pk, **payload,
        }, follow=True)

    def test_first_stay_without_an_employee_shift_starts_first_watch(self):
        from users.newcomers import FIRST, first_watches

        employee = self.stay.resident.employee
        employee.hired_at = self.outgoing.starts_on
        employee.save(update_fields=['hired_at'])
        info = first_watches(employee_ids=[employee.pk])[employee.pk]
        self.assertEqual(info.started, timezone.localdate(self.stay.starts_at))
        self.assertEqual(info.label(self.outgoing.ends_on), FIRST)
        self.assertEqual(info.label(self.outgoing.ends_on + timedelta(days=1)), '')

    def test_recent_bed_record_does_not_restart_badges_for_long_serving_employee(self):
        from users.newcomers import first_watches

        employee = self.stay.resident.employee
        day = timezone.localdate(self.stay.starts_at)
        employee.hired_at = day - timedelta(days=180)
        employee.save(update_fields=['hired_at'])
        person = first_watches(employee_ids=[employee.pk])[employee.pk]
        self.assertEqual(person.label(day - timedelta(days=1)), '')
        self.assertEqual(person.label(day), '')

    def test_housing_title_uses_schedule_and_brigade_when_deputy_is_not_assigned(self):
        composition = WatchComposition.objects.create(code='mixed-12', name='Смешанные графики')
        period = WatchPeriod.objects.create(name='Заезд QA', watch_composition=composition,
                                            starts_on=self.target.starts_on, ends_on=self.target.ends_on)
        _, batch = self._confirmed_batch(period)
        plain = WorkSchedule.objects.get(code='schedule_12')
        previous = WorkSchedule.objects.create(code='schedule_12_1_2026', name='График №12/1', brigade_count=4)

        def add_person(name, schedule, brigade):
            employee = self._employee(name, watch_composition=composition, work_schedule=schedule, brigade_number=brigade)
            self._routing_row(employee=employee, batch=batch)

        add_person('Первый сотрудник', plain, 1)
        add_person('Второй сотрудник', previous, 3)
        self.assertEqual(watch_title(period, batch=batch), 'Вахта №2 · Косарев')
        add_person('Третий сотрудник', plain, 3)
        self.assertEqual(watch_title(period, batch=batch), period.name)

    def test_period_title_uses_current_deputy_seat_and_ignores_unseated_or_dismissed_predecessor(self):
        period = self.target
        original = EmployeeAccess.objects.get(role=self.deputy_role, access_code=period.watch_composition.code).employee
        successor = self._employee('Преемник на заезде', watch_composition=period.watch_composition)
        EmployeeAccess.objects.create(employee=successor, role=self.deputy_role, access_code='qa-period-new',
                                      status=EmployeeAccess.Status.ACTIVATED)
        self.assertEqual(watch_title(period), 'Вахта №2 · Косарев')
        DeputySeat.objects.filter(code='b').update(employee=successor)
        self.assertEqual(watch_title(period), 'Вахта №2 · Преемник')
        successor.is_active = False
        successor.save(update_fields=['is_active'])
        self.assertEqual(watch_title(period), period.name)
        self.assertTrue(original.is_active)

    def test_excel_activation_preserves_evidence_until_checkout(self):
        initial = list(EmployeeBedOccupancy.objects.values())
        plan = self.prepare()
        self.assertEqual(plan.beds, {str(self.person.pk): self.beds[0].stable_id})
        view = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        self.assertContains(view, 'Вахта №1 · Арбузов')
        self.assertContains(view, 'Вахта №2 · Косарев')
        self.assertContains(view, 'Койка занята в эти даты')
        self.assertContains(view, f'В Excel {self.unnumbered.full_name}')
        self.assertContains(self.change('activate', revision=plan.revision), 'Подтвердите активацию')
        plan.refresh_from_db()
        self.assertIsNone(plan.activated_at)
        self.assertContains(self.change('activate', revision=plan.revision, confirm=1), 'Косарев действует')
        self.assertContains(self.change('activate', revision=plan.revision, confirm=1), 'уже действует')
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), initial)
        plan.refresh_from_db()
        self.assertEqual(watch_slots(timezone.now())[0], self.target)
        row = operator_plan(plan, timezone.now())['rows'][0]
        self.assertNotIn('checkin_url', row)
        released = self.client.post(reverse('settlement_occupancy_create'), {
            'action': 'release', 'occupancy_id': self.stay.pk, 'bed_stable_id': self.beds[0].stable_id,
        }, content_type='application/json')
        self.assertEqual(released.status_code, 200, released.content)
        self.stay.refresh_from_db()
        self.assertIsNotNone(self.stay.terminated_at)
        row = operator_plan(plan, timezone.now())['rows'][0]
        token = parse_qs(urlsplit(row['checkin_url']).query)['arrival_project'][0]
        self.assertContains(self.client.get(row['checkin_url']), self.person.full_name)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 1)
        response = self.client.post(reverse('settlement_bed_checkin'), {
            'arrival_project': token, 'subject': f'employee:{self.person.pk}', 'bed_stable_id': self.beds[0].stable_id,
            'arrival': self.today.isoformat(), 'departure': self.target.ends_on.isoformat(),
        }, content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(EmployeeBedOccupancy.objects.filter(physical_bed=self.beds[0]).count(), 2)

    def test_stale_roster_does_not_activate_or_erase_edits(self):
        plan = self.prepare()
        self.assertContains(self.change('move', revision=plan.revision, employee=self.unnumbered.pk,
                                        bed=self.beds[2].stable_id), 'Койка в плане обновлена')
        self.assertContains(self.change('activate', revision=plan.revision, confirm=1), 'План уже изменился')
        plan.refresh_from_db()
        ArrivalRosterVersion._base_manager.filter(pk=plan.roster_id).update(
            status=ArrivalRosterVersion.Status.SUPERSEDED, superseded_at=timezone.now(),
        )
        self.assertContains(self.change('activate', revision=plan.revision, confirm=1), 'актуальная версия списка')
        self.assertEqual(self.change('activate', revision=plan.revision, confirm=1).status_code, 200)
        plan.refresh_from_db()
        self.assertIsNone(plan.activated_at)
        self.assertEqual(plan.beds[str(self.unnumbered.pk)], self.beds[2].stable_id)
        self.assertEqual(Client().post(reverse('settlement_housing_watch_change'), {'action': 'activate'}).status_code, 403)


class HousingPreparationTests(TestCase, HousingWatchScenario):
    def setUp(self):
        self.seed()
        WatchPeriod.objects.update(is_active=False)
        self.enterContext(self.settings(PORTAL_PRIVATE_MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()
        self.url = reverse('settlement_preparation_create')
        self.outgoing_deputy = EmployeeAccess.objects.get(role=self.deputy_role, access_code=self.composition.code).employee
        self.incoming_deputy = EmployeeAccess.objects.get(role=self.deputy_role, access_code='qa-next-crew').employee

    def create_board(self):
        response = self.client.post(self.url, {
            'outgoing_deputy': self.outgoing_deputy.pk,
            'incoming_deputy': self.incoming_deputy.pk,
            'arrival_from': self.today + timedelta(days=6),
            'arrival_until': self.today + timedelta(days=7),
        }, follow=True)
        self.assertContains(response, 'Вахта №1 · Арбузов')
        self.assertContains(response, 'Вахта №2 · Косарев')
        self.assertContains(response, 'пустая карта готова')
        return HousingPreparation.objects.get()

    def test_create_board_and_go_directly_to_arrival_excel(self):
        before = list(EmployeeBedOccupancy.objects.values())
        response = self.client.post(self.url, {
            'outgoing_deputy': self.outgoing_deputy.pk,
            'incoming_deputy': self.incoming_deputy.pk,
            'arrival_from': self.today + timedelta(days=6),
            'arrival_until': self.today + timedelta(days=7),
            'next_step': 'excel',
        })
        self.assertRedirects(response, reverse('next_housing_import') + '?upload=1')
        board = HousingPreparation.objects.get()
        self.assertEqual(board.state, HousingPreparation.State.DRAFT)
        self.assertEqual(board.beds, {})
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), before)

    def schedule_employee(self, code, brigade, *, number, name=None, **fields):
        schedule, _ = WorkSchedule.objects.get_or_create(
            code=code, defaults={'name': SCHEDULE_DESIGNATIONS[code],
                                 'brigade_count': 2 if code.startswith('schedule_11') else 4},
        )
        return self._employee(name or f'Сотрудник проверки {number}', personnel_number=number,
                              work_schedule=schedule, brigade_number=brigade, **fields)

    def search_result(self, employee, board=None):
        params = {'q': employee.personnel_number}
        if board:
            params['preparation'] = board.pk
        result = self.client.get(reverse('settlement_bed_checkin_people'), params)
        self.assertEqual(result.status_code, 200)
        return next(row for row in result.json()['results'] if row['id'] == f'employee:{employee.pk}')

    def test_schedule_list_uses_incoming_deputy_and_all_four_schedule_variants(self):
        board = self.create_board()
        expected = {'Арбузов': set(), 'Косарев': set()}
        schedule_crews = {
            'schedule_11': ('Косарев', 'Арбузов'),
            'schedule_11_1_2026': ('Арбузов', 'Косарев'),
            'schedule_12': ('Косарев', 'Косарев', 'Арбузов', 'Арбузов'),
            'schedule_12_1_2026': ('Арбузов', 'Арбузов', 'Косарев', 'Косарев'),
        }
        for index, (code, crews) in enumerate(schedule_crews.items()):
            for brigade, crew in enumerate(crews, start=1):
                worker = self.schedule_employee(code, brigade, number=f'Q{index}{brigade}')
                expected[crew].add(worker.pk)
        inactive = self.schedule_employee('schedule_12', 2, number='Q-inactive', is_active=False)
        dismissed = self.schedule_employee('schedule_12', 2, number='Q-dismissed',
                                            dismissed_at=board.arrival_from - timedelta(days=1))
        future_hire = self.schedule_employee('schedule_12', 2, number='Q-future',
                                              hired_at=board.arrival_from + timedelta(days=1))
        machine = self.schedule_employee('schedule_12', 2, number='@excavator:8162')
        unstructured = self._employee('Сотрудник только со свободным текстом', rotation='Бригада №2')
        for seat, crew in (('b', 'Косарев'), ('a', 'Арбузов')):
            with self.subTest(crew=crew):
                board.incoming_watch_seat = seat
                ids = {row['id'] for row in preparation_watch_people(board)}
                self.assertEqual(ids & (expected['Арбузов'] | expected['Косарев']), expected[crew])
                self.assertFalse(ids & {inactive.pk, dismissed.pk, future_hire.pk, machine.pk, unstructured.pk})

        # A manual preparation without a confirmed seat remains available for reconciliation.
        board.incoming_watch_seat = ''
        board.save(update_fields=['incoming_watch_seat'])
        self.assertEqual(preparation_watch_people(board), [])
        self.assertIsNone(self.search_result(worker, board)['watch_matches'])

    def test_fixed_watch_keeps_roster_during_vacancy_and_historic_deputy_after_replacement(self):
        board = self.create_board()
        self.assertEqual((board.outgoing_watch_seat, board.incoming_watch_seat), ('a', 'b'))
        person = self.schedule_employee('schedule_11_1_2026', 2, number='Q-handover')
        DeputySeat.objects.filter(code='b').update(employee=None)
        self.assertIn(person.pk, {r['id'] for r in preparation_watch_people(board)})
        self.assertIn('Вахта №2 · вакансия', board.incoming_watch_name)
        new_deputy = self._employee('Преемник Тестовый Руководитель')
        DeputySeat.objects.filter(code='b').update(employee=new_deputy)
        self.assertEqual(board.incoming_watch_name, f'Вахта №2 · {new_deputy.full_name}')
        self.assertEqual(board.incoming_deputy_id, self.incoming_deputy.pk)
        board.state = HousingPreparation.State.ARCHIVED
        board.save(update_fields=['state'])
        snapshot = self.incoming_deputy.full_name
        self.incoming_deputy.full_name = 'Переименованный сотрудник QA'
        self.incoming_deputy.save(update_fields=['full_name'])
        board.refresh_from_db()
        self.assertEqual(board.incoming_watch_name, f'Вахта №2 · {snapshot} (снимок карты)')

    def test_stale_setup_rejects_replaced_leader_and_refreshed_form_allows_manual_choice(self):
        def form_revision():
            page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
            return page.context['housing_preparation']['setup_form']['watch_revision'].value()

        data = dict(outgoing_deputy=self.outgoing_deputy.pk, incoming_deputy=self.incoming_deputy.pk,
                    arrival_from=self.today, arrival_until=self.today, watch_revision=form_revision())
        successor = self._employee('Преемник на момент подачи')
        DeputySeat.objects.filter(code='b').update(employee=successor)
        self.assertContains(self.client.post(self.url, data, follow=True), 'Обновите карту и выберите вахты снова')
        self.assertFalse(HousingPreparation.objects.exists())
        data['watch_revision'] = form_revision()
        self.assertContains(self.client.post(self.url, data, follow=True), 'Вахта не определена')
        board = HousingPreparation.objects.get()
        self.assertEqual((board.outgoing_watch_seat, board.incoming_watch_seat), ('a', ''))
        self.assertEqual(preparation_watch_people(board), [])

    def test_vacant_permanent_watch_can_prepare_export_and_pass_to_new_holder(self):
        def setup_page():
            return self.client.get(reverse('settlement_map'), {'mode': 'next'})

        page = setup_page()
        data = dict(outgoing_deputy='seat:a', incoming_deputy='seat:b',
                    arrival_from=self.today, arrival_until=self.today,
                    watch_revision=page.context['housing_preparation']['setup_form']['watch_revision'].value())
        DeputySeat.objects.filter(code='b').update(employee=None)
        self.assertContains(self.client.post(self.url, data, follow=True), 'Обновите карту и выберите вахты снова')
        page = setup_page()
        self.assertContains(page, 'Вахта №2 · вакансия')
        data['watch_revision'] = page.context['housing_preparation']['setup_form']['watch_revision'].value()
        self.assertContains(self.client.post(self.url, data, follow=True), 'пустая карта готова')
        board = HousingPreparation.objects.get()
        self.assertEqual((board.outgoing_watch_seat, board.outgoing_deputy_id), ('a', self.outgoing_deputy.pk))
        self.assertEqual((board.incoming_watch_seat, board.incoming_deputy_id), ('b', None))
        worker = self.schedule_employee('schedule_11_1_2026', 2, number='QA-vacancy-watch')
        self.assertIn(worker.pk, {r['id'] for r in preparation_watch_people(board)})
        export = self.client.get(reverse('settlement_current_housing_export'), {'mode': 'next'})
        self.assertEqual(export.status_code, 200)
        with BytesIO(b''.join(export.streaming_content)) as buffer:
            book = load_workbook(buffer, read_only=True)
            self.assertIn('КИС 5', book.sheetnames)
            book.close()
        replacement = self._employee('Преемник вакантной должности QA')
        DeputySeat.objects.filter(code='b').update(employee=replacement)
        self.assertEqual(board.incoming_watch_name, f'Вахта №2 · {replacement.full_name}')
        from assignments.housing_crew import can_open_housing_crew
        access = EmployeeAccess.objects.create(employee=replacement, role=self.deputy_role, access_code='qa-new-holder',
                                               status=EmployeeAccess.Status.ACTIVATED)
        self.assertTrue(can_open_housing_crew(access, board))
        board.state = HousingPreparation.State.ARCHIVED
        board.save(update_fields=['state'])
        self.assertFalse(can_open_housing_crew(access, board))
        self.assertIsNone(board.incoming_deputy_id)
        self.assertIn('Вахта №2 · вакансия', board.incoming_watch_name)

    def test_migration_backfills_proven_watch_seats_only_and_preserves_people_and_beds(self):
        from hashlib import sha256
        from importlib import import_module

        from django.apps import apps
        from django.db import connection

        migration = import_module('settlement.migrations.0034_housing_watch_seats')
        number = 'QA-historical'
        self.outgoing_deputy.personnel_number = number
        self.outgoing_deputy.save(update_fields=['personnel_number'])
        identity = f'{number}|{self.outgoing_deputy.full_name.casefold()}'
        board = self.create_board()
        seat = {self.beds[0].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        HousingPreparation.objects.filter(pk=board.pk).update(outgoing_watch_seat='', incoming_watch_seat='', beds=seat)
        archived = HousingPreparation.objects.create(
            outgoing_deputy=self.outgoing_deputy, incoming_deputy=self.incoming_deputy, created_by=self.access,
            state=HousingPreparation.State.ARCHIVED, arrival_from=board.arrival_from, arrival_until=board.arrival_until,
        )
        with patch.dict(migration.HISTORICAL_SEATS, {sha256(identity.encode()).hexdigest(): 'a'}):
            migration.populate_watch_seats(apps, connection.schema_editor())
            board.refresh_from_db()
            archived.refresh_from_db()
            self.assertEqual((board.outgoing_watch_seat, board.incoming_watch_seat), ('a', 'b'))
            self.assertEqual((archived.outgoing_watch_seat, archived.incoming_watch_seat), ('a', ''))
            self.assertEqual((board.outgoing_deputy_id, board.incoming_deputy_id, board.beds),
                             (self.outgoing_deputy.pk, self.incoming_deputy.pk, seat))
            self._employee('Исторический тёзка по номеру', personnel_number=number)
            HousingPreparation.objects.filter(pk=archived.pk).update(outgoing_watch_seat='')
            migration.populate_watch_seats(apps, connection.schema_editor())
            archived.refresh_from_db()
            self.assertEqual((archived.outgoing_watch_seat, archived.incoming_watch_seat), ('', ''))

    def test_schedule_and_manual_pickers_use_personnel_id_and_refresh_after_each_bed_change(self):
        board = self.create_board()
        same_name = 'Однофамилец Тестовый Сотрудник'
        other = self.schedule_employee('schedule_11', 2, number='186', name=same_name)
        incoming = self.schedule_employee('schedule_12', 2, number='1228', name=same_name,
                                          personnel_position=self.position)
        unknown = self._employee('Неуточнённый профиль', personnel_number='Q-unknown')
        baseline = list(EmployeeBedOccupancy.objects.values())
        map_page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        self.assertContains(map_page, '<b data-preparation-extension-count>0</b>')
        self.assertContains(map_page, '<b data-watch-pending-count>0</b>')
        for mark in ('data-preparation-watch-open', 'data-preparation-queue-open', 'data-preparation-query',
                     'data-vacancy-count', 'data-watch-pending-open'):
            self.assertContains(map_page, mark)
        rows = {row['id']: row for row in map_page.context['preparation_watch_people']}
        self.assertEqual(rows[incoming.pk]['number'], '1228')
        self.assertEqual(rows[incoming.pk]['category_label'], 'Рабочий')
        self.assertContains(map_page, f'data-queue-category="Рабочий" data-queue-position="{self.position.name}"')
        self.assertNotIn(other.pk, rows)
        for worker, label, matches in (
            (other, 'Вахта №1', False), (incoming, 'Вахта №2', True),
        ):
            result = self.search_result(worker, board)
            self.assertEqual((result['schedule'], result['brigade']), (worker.work_schedule.name, 2))
            self.assertEqual(result['watch_label'], label)
            self.assertIs(result['watch_matches'], matches)
        self.assertIsNone(self.search_result(unknown, board)['watch_matches'])
        self.assertTrue({'watch_label', 'watch_matches', 'schedule', 'brigade'}.isdisjoint(
            self.search_result(other),
        ))

        search_url = reverse('settlement_bed_checkin_people')
        self.assertEqual(Client().get(search_url, {'q': '186', 'preparation': board.pk}).status_code, 403)
        url = reverse('settlement_preparation_bed', args=[board.pk])
        first, second = [bed.stable_id for bed in self.beds[:2]]
        payload = {'revision': board.revision, 'bed': first, 'employee': other.pk, 'shift': 'day'}
        self.assertEqual(Client().post(url, payload).status_code, 403)
        manual = self.client.post(url, payload)
        self.assertEqual(manual.status_code, 200)
        self.assertEqual(manual.json()['seat']['personnel_number'], '186')
        marker = f'data-queue-person="{incoming.pk}"'
        self.assertIn(marker, manual.json()['watch_people_rows'])
        payload.update(revision=manual.json()['revision'], bed=second, employee=incoming.pk)
        selection = self.client.post(url, payload)
        self.assertEqual(selection.status_code, 200)
        self.assertNotIn(marker, selection.json()['watch_people_rows'])
        self.assertEqual(self.client.post(url, payload).status_code, 409)
        duplicate = {**payload, 'revision': selection.json()['revision'], 'bed': self.beds[2].stable_id}
        self.assertEqual(self.client.post(url, duplicate).status_code, 409)
        board.refresh_from_db()
        self.assertEqual({bed: seat['employee'] for bed, seat in board.beds.items()},
                         {first: other.pk, second: incoming.pk})
        cleared = self.client.post(url, {**payload, 'revision': board.revision, 'employee': ''})
        self.assertEqual(cleared.status_code, 200)
        self.assertIn(marker, cleared.json()['watch_people_rows'])
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), baseline)
        board.state = HousingPreparation.State.ARCHIVED
        board.save(update_fields=['state'])
        self.assertEqual(self.client.get(search_url, {'q': '1228', 'preparation': board.pk}).status_code, 404)

    def test_dated_rules_change_both_preparation_lists_but_keep_the_existing_bed(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from users.models import WatchRuleVersion
        from users.watch_rules import watch_rules_on

        board = self.create_board()
        day = board.arrival_from
        booked = {self.beds[0].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        board.beds = booked
        board.save(update_fields=['beds'])
        worker = self.schedule_employee('schedule_12', 2, number='QA-split')
        partial = self._employee('Старое название графика QA', rotation=worker.work_schedule.name, brigade_number=2)
        conflict = self._employee('Несогласованный номер QA', rotation=worker.work_schedule.name + ' Бригада №1',
                                  brigade_number=2)
        whole = WorkSchedule.objects.create(code='qa-whole-watch', name='Целиком одна вахта', brigade_count=0)
        unnumbered = self._employee('Сотрудник без бригады QA', work_schedule=whole)
        rules = watch_rules_on(day)
        rules['schedule_12'][2] = 'a'
        rules[whole.code] = {0: 'b'}
        WatchRuleVersion.objects.create(effective_from=day, rules=rules, updated_by=self.access.employee)
        group = {worker.pk, partial.pk, conflict.pk, unnumbered.pk}
        for arrival, seat, expected in (
            (day - timedelta(days=1), 'a', set()), (day - timedelta(days=1), 'b', {worker.pk, partial.pk}),
            (day, 'a', {worker.pk, partial.pk}), (day, 'b', {unnumbered.pk}),
        ):
            with self.subTest(arrival=arrival, seat=seat):
                board.arrival_from, board.incoming_watch_seat = arrival, seat
                with CaptureQueriesContext(connection) as queries:
                    rows = preparation_watch_people(board, queue={})
                self.assertEqual(group & {row['id'] for row in rows}, expected)
                self.assertNotIn(self.person.pk, {row['id'] for row in rows})
                self.assertEqual(sum('users_watchruleversion' in q['sql'] for q in queries), 1)
        board.refresh_from_db()
        self.assertEqual(board.beds, booked)
        self.assertEqual(board.incoming_watch_seat, 'b')

    def test_preparation_watch_changes_only_on_applied_official_period_start(self):
        board = self.create_board()
        worker = self.schedule_employee('schedule_11', 2, number='186', watch_composition=self.composition)
        schedule, _ = WorkSchedule.objects.get_or_create(
            code='schedule_11_1_2026', defaults={'name': 'График №11/1', 'brigade_count': 2},
        )
        period = WatchPeriod.objects.create(
            name='Официальный перевод QA', watch_composition=self.target.watch_composition,
            starts_on=board.arrival_from, ends_on=board.arrival_from + timedelta(days=14),
        )
        decision = create_employee_watch_profile_change_draft(
            employee_id=worker.pk, effective_watch_period_id=period.pk,
            new_work_schedule_id=schedule.pk, new_brigade_number=2,
            new_watch_composition_id=period.watch_composition_id,
            basis_kind=EmployeeWatchProfileChange.BasisKind.OFFICIAL_ORDER, basis_number='QA-186',
            basis_date=self.today, basis='Проверочный перевод на заезд.', actor_access_id=self.timekeeper_access.pk,
        )
        self.assertNotIn(worker.pk, {r['id'] for r in preparation_watch_people(board)})
        self.assertIs(self.search_result(worker, board)['watch_matches'], False)
        apply_employee_watch_profile_change(change_id=decision.pk, actor_access_id=self.timekeeper_access.pk)
        row = next(r for r in preparation_watch_people(board) if r['id'] == worker.pk)
        self.assertEqual((row['schedule'], row['brigade']), (schedule.name, 2))
        self.assertIs(self.search_result(worker, board)['watch_matches'], True)
        board.arrival_from -= timedelta(days=1)
        board.save(update_fields=['arrival_from'])
        self.assertNotIn(worker.pk, {r['id'] for r in preparation_watch_people(board)})
        earlier = self.search_result(worker, board)
        self.assertEqual((earlier['watch_label'], earlier['schedule']), ('Вахта №1', worker.work_schedule.name))
        self.assertIs(earlier['watch_matches'], False)
        worker.refresh_from_db()
        self.assertEqual(worker.work_schedule.code, 'schedule_11')

    def test_arrivals_before_beds_respect_deputy_decisions_across_imports(self):
        from assignments.housing_crew import housing_roster
        board = self.create_board()
        person = self.schedule_employee('schedule_12', 2, number='1228')
        workbook = Workbook()
        workbook.active.append(['ФИО', 'Таб. №'])
        workbook.active.append([person.full_name, person.personnel_number])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        self.assertIn(person.pk, housing_roster(board)[0])
        self.assertNotIn(person.pk, housing_roster(board)[1])
        board.arrival_decisions = {str(person.pk): {'coming': False, 'actor': self.access.pk, 'at': self.moment.isoformat()}}
        board.save(update_fields=['arrival_decisions'])
        self.client.post(reverse('next_housing_import') + '?source=arrivals', {
            'action': 'preview', 'arrivals': SimpleUploadedFile('preparation-qa.xlsx', data.getvalue()),
        })
        queue = preparation_queue(board)
        self.assertEqual(queue['remaining'], 0)
        self.assertTrue(queue['excluded'][0]['deputy_declined'])
        self.assertNotIn(person.pk, housing_roster(board)[0])
        self.assertIn(person.pk, housing_roster(board, include_declined=True)[0])
        self.assertFalse(self.search_result(person, board)['can_pick'])
        board.arrival_decisions = {}
        board.save(update_fields=['arrival_decisions'])
        self.assertIn(person.pk, housing_roster(board)[1])
        self.assertEqual(preparation_queue(board)['remaining'], 1)
        self.assertTrue(self.search_result(person, board)['can_pick'])

    def test_clerk_pending_status_is_reversible_and_neutral_for_crew(self):
        from assignments.housing_crew import housing_roster

        board = self.create_board()
        person, twin = [self.schedule_employee('schedule_12', 2, number=number, name='Сотрудник Учебный')
                        for number in ('Q-701', 'Q-702')]
        roster = housing_roster(board)
        self.assertIn(person.pk, roster[0])
        url = reverse('settlement_preparation_watch_status', args=[board.pk])
        data = {'revision': board.revision, 'employee': person.pk, 'action': 'defer'}
        self.assertEqual(Client().post(url, data).status_code, 403)
        self.assertEqual(self.client.post(url, {**data, 'action': 'decline'}).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, 'employee': self.outgoing_deputy.pk}).status_code, 409)
        result = self.client.post(url, data)
        self.assertEqual(result.status_code, 200)
        html = result.json()['watch_people_rows']
        self.assertIn('data-watch-status="return"', html)
        self.assertIn('data-watch-label="Вахта №2" data-brigade="2"', html)
        self.assertIn('data-queue-name="Сотрудник Учебный" data-queue-number="Q-701"', html)
        self.assertNotIn(f'data-queue-person="{person.pk}"', html)
        self.assertIn(f'data-queue-person="{twin.pk}"', html)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        board.refresh_from_db()
        self.assertEqual(board.beds, {})
        self.assertEqual(board.revision, result.json()['revision'])
        self.assertEqual(housing_roster(board), roster)
        page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        self.assertEqual([p['id'] for p in page.context['pending_watch_people']], [person.pk])
        self.assertNotIn(person.pk, {p['id'] for p in page.context['preparation_watch_people']})
        self.assertContains(page, 'data-watch-pending-count>1<')
        self.assertContains(page, 'data-vacancy-count')
        self.assertTrue(self.search_result(person, board)['can_pick'])
        result = self.client.post(url, {**data, 'revision': board.revision, 'action': 'return'})
        self.assertEqual(result.status_code, 200)
        self.assertIn(f'data-queue-person="{person.pk}"', result.json()['watch_people_rows'])
        board.refresh_from_db()
        self.assertEqual(board.arrival_decisions, {})
        self.assertEqual(housing_roster(board), roster)
        self.assertEqual(board.beds, {})

    def test_pending_clerk_cannot_override_crew_and_direct_bed_resolves_pending(self):
        board = self.create_board()
        person = self.schedule_employee('schedule_12', 2, number='Q-703')
        url = reverse('settlement_preparation_watch_status', args=[board.pk])
        for coming in (True, False):
            board.arrival_decisions = {str(person.pk): {'coming': coming}}
            board.save(update_fields=['arrival_decisions'])
            for action in ('defer', 'return'):
                response = self.client.post(url, {'revision': board.revision, 'employee': person.pk, 'action': action})
                self.assertEqual(response.status_code, 409)
        board.arrival_decisions = {}
        board.save(update_fields=['arrival_decisions'])
        data = {'revision': board.revision, 'employee': person.pk, 'action': 'defer'}
        result = self.client.post(url, data)
        self.assertEqual(result.status_code, 200)
        seat = self.client.post(reverse('settlement_preparation_bed', args=[board.pk]), {
            'revision': result.json()['revision'], 'employee': person.pk, 'bed': self.beds[0].stable_id,
        })
        self.assertEqual(seat.status_code, 200)
        board.refresh_from_db()
        self.assertNotIn(str(person.pk), board.arrival_decisions)
        self.assertEqual(self.client.post(url, {**data, 'revision': board.revision}).status_code, 409)
        board.state = HousingPreparation.State.ACTIVE
        board.save(update_fields=['state'])
        self.assertEqual(self.client.post(url, data).status_code, 404)

    def test_external_guest_in_plan_is_unique_movable_and_separate_from_current_map(self):
        board = self.create_board()
        current = list(EmployeeBedOccupancy.objects.values())
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        created = self.client.post(reverse('settlement_external_resident_create'), data={
            'resident_type': 'CONTRACTOR', 'full_name': 'Гостев Пётр Тестовый',
            'position_title': 'Монтажник', 'organization': 'ООО Тестовая',
            'phone': '+7 900 111-22-33', 'sex': Employee.Sex.MALE,
        }, content_type='application/json')
        self.assertEqual(created.status_code, 201, created.content)
        guest = created.json()['resident']['id']
        url = reverse('settlement_preparation_bed', args=[board.pk])
        first, second = (bed.stable_id for bed in self.beds[:2])
        data = {'revision': board.revision, 'bed': first, 'external_resident': guest, 'shift': 'night'}
        result = self.client.post(url, data)
        self.assertEqual(result.status_code, 200, result.content)
        seat = result.json()['seat']
        self.assertEqual((seat['id'], seat['external_id']), (None, guest))
        self.assertNotIn('phone', seat)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        board.refresh_from_db()
        data.update(revision=board.revision, bed=second)
        for extra in ({}, {'employee': self.person.pk}, {'external_resident': self.stay.resident_id},
                      {'arrival_key': 'wrong'}, {'source_bed': first}):
            self.assertEqual(self.client.post(url, {**data, **extra}).status_code, 409)
        view = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        self.assertContains(view, f'data-preparation-external="{guest}"')
        self.assertContains(view, 'Гостев Пётр Тестовый')
        self.assertContains(view, f'data-resident-id="plan:external:{guest}"')
        text = self.client.get(reverse('settlement_housing_list_text'), {'mode': 'next'}).json()['text']
        self.assertEqual(text.count('Гостев Пётр Тестовый'), 1)
        self.assertNotIn('111-22-33', text)
        export = self.client.get(reverse('settlement_current_housing_export'), {'mode': 'next'})
        book = load_workbook(BytesIO(b''.join(export.streaming_content)), read_only=True)
        try:
            self.assertIn(('Гостев Пётр Тестовый', 'ночь'), {row[9:11] for row in book['КИС 5'].values})
        finally:
            book.close()
        self.assertEqual(self.client.post(url, {
            'revision': board.revision, 'bed': first, 'employee': self.person.pk,
        }).status_code, 409)
        person = self.client.post(url, {'revision': board.revision, 'bed': second, 'employee': self.person.pk})
        self.assertEqual(person.status_code, 200)
        swapped = self.client.post(url, {
            'revision': person.json()['revision'], 'bed': second, 'source_bed': first,
        })
        self.assertEqual(swapped.json()['seat']['external_id'], guest)
        self.assertEqual(swapped.json()['source_seat']['id'], self.person.pk)
        removed = self.client.post(url, {'revision': swapped.json()['revision'], 'bed': second})
        self.assertEqual(removed.status_code, 200)
        board.refresh_from_db()
        self.assertNotIn(second, board.beds)
        self.assertEqual(board.beds[first]['employee'], self.person.pk)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), current)

    def test_housing_hold_groups_are_exclusive_and_reversible(self):
        board = self.create_board()
        person = self.schedule_employee('schedule_12', 2, number='Q-705')
        url = reverse('settlement_preparation_watch_status', args=[board.pk])
        data = {'revision': board.revision, 'employee': person.pk}
        self.assertEqual(self.client.post(url, {**data, 'action': 'unknown'}).status_code, 400)
        for action in ('defer', 'sick', 'study', 'later', 'return'):
            result = self.client.post(url, {**data, 'action': action})
            self.assertEqual(result.status_code, 200, result.content[:150])
            self.assertEqual(self.client.post(url, {**data, 'action': 'sick'}).status_code, 409)
            data['revision'] = result.json()['revision']
            board.refresh_from_db()
            self.assertFalse(board.beds)
            page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
            matches = [group['code'] for group in page.context['watch_lists']
                       for p in group['people'] if p['id'] == person.pk]
            if action == 'return':
                self.assertEqual(matches, [])
                self.assertFalse(board.arrival_decisions)
            else:
                self.assertEqual(matches, [action])
                self.assertIsNone(board.arrival_decisions[str(person.pk)]['coming'])
                self.assertNotIn(person.pk, {p['id'] for p in page.context['preparation_watch_people']})

    def test_verified_arrival_can_be_held_and_restored_to_the_same_excel_row(self):
        from assignments.housing_crew import housing_roster

        board = self.create_board()
        person = self.schedule_employee('schedule_12', 2, number='Q-706')
        workbook = Workbook()
        workbook.active.append(['ФИО', 'Таб. №'])
        workbook.active.append([person.full_name, person.personnel_number])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        self.client.post(reverse('next_housing_import') + '?source=arrivals', {
            'action': 'preview', 'arrivals': SimpleUploadedFile('arrivals.xlsx', data.getvalue()),
        })
        page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        queue = page.context['preparation_queue']
        key = queue['rows'][0]['key']
        url = reverse('settlement_preparation_watch_status', args=[board.pk])
        board.refresh_from_db()
        roster = housing_roster(board)
        self.assertIn(person.pk, roster[1])
        fields = {'revision': board.revision, 'employee': person.pk, 'action': 'later',
                  'arrival_key': key, 'arrival_revision': queue['revision']}
        self.assertEqual(self.client.post(url, {**fields, 'arrival_revision': 'old'}).status_code, 409)
        result = self.client.post(url, fields)
        self.assertEqual(result.status_code, 200, result.content[:150])
        self.assertEqual(result.json()['remaining'], 0)
        page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        self.assertEqual(page.context['preparation_queue']['remaining'], 0)
        self.assertEqual(page.context['preparation_queue']['ready'], [])
        self.assertContains(page, 'data-watch-reason="later"', count=1)
        board.refresh_from_db()
        self.assertEqual(housing_roster(board), roster)
        review = self.client.get(reverse('next_housing_import') + '?source=arrivals')
        self.assertEqual(review.context['already_prepared'], 0)
        self.assertContains(review, 'Подбор отложен')
        result = self.client.post(url, {'employee': person.pk, 'action': 'return', 'revision': result.json()['revision']})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['remaining'], 1)
        self.assertIn(f'data-queue-key="{key}"', result.json()['queue_rows'])
        self.assertNotIn('data-watch-reason="later"', result.json()['watch_people_rows'])

    def test_arrival_queue_and_schedule_picker_handle_same_names_and_exclusion_by_id(self):
        board = self.create_board()
        linked = self.schedule_employee('schedule_12', 2, number='1228')
        twins = [self.schedule_employee('schedule_12', 2, name='Совпадение Учебное', number=n)
                 for n in ('Q-601', 'Q-602')]
        workbook = Workbook()
        workbook.active.append(['ФИО', 'Таб. №'])
        workbook.active.append([linked.full_name, linked.personnel_number])
        workbook.active.append([twins[0].full_name, ''])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        self.client.post(reverse('next_housing_import') + '?source=arrivals', {
            'action': 'preview', 'arrivals': SimpleUploadedFile('preparation-qa.xlsx', data.getvalue()),
        })
        page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        queue = page.context['preparation_queue']
        exact, ambiguous = queue['rows']
        self.assertEqual(exact['employee']['id'], linked.pk)
        self.assertFalse(exact['verify_identity'])
        self.assertTrue(ambiguous['verify_identity'])
        self.assertEqual({row['id'] for row in ambiguous['choices']}, {t.pk for t in twins})
        ids = {row['id'] for row in page.context['preparation_watch_people']}
        self.assertNotIn(linked.pk, ids)
        self.assertTrue({t.pk for t in twins}.issubset(ids))
        decision_url = reverse('settlement_preparation_arrival_decision', args=[board.pk])
        seat_url = reverse('settlement_preparation_bed', args=[board.pk])
        payload = {'revision': board.revision, 'bed': self.beds[1].stable_id, 'employee': linked.pk}
        excluded = self.client.post(decision_url, {
            'key': exact['key'], 'action': 'exclude', 'revision': queue['revision'],
        })
        self.assertEqual(excluded.status_code, 200)
        self.assertNotIn(f'data-queue-person="{linked.pk}"', excluded.json()['watch_people_rows'])
        self.assertIn(f'data-queue-person="{twins[0].pk}"', excluded.json()['watch_people_rows'])
        queue = preparation_queue(board)
        self.assertNotIn(linked.pk, {r['id'] for r in preparation_watch_people(board, queue)})
        result = self.search_result(linked, board)
        self.assertIs(result['can_pick'], False)
        self.assertIn('Не заезжает', result['pick_reason'])
        denied = self.client.post(seat_url, payload)
        self.assertEqual(denied.status_code, 409)
        self.assertIn('Не заезжает', denied.json()['error'])
        board.refresh_from_db()
        self.assertEqual(board.beds, {})
        restored = self.client.post(decision_url, {
            'key': exact['key'], 'action': 'restore', 'revision': queue['revision'],
        })
        self.assertEqual(restored.status_code, 200)
        self.assertNotIn(f'data-queue-person="{linked.pk}"', restored.json()['watch_people_rows'])
        self.assertIs(self.search_result(linked, board)['can_pick'], True)
        queue = preparation_queue(board)
        chosen = self.client.post(seat_url, {
            **payload, 'arrival_key': exact['key'], 'arrival_revision': queue['revision'],
        })
        self.assertEqual(chosen.status_code, 200)
        self.assertEqual(chosen.json()['seat']['id'], linked.pk)
        self.assertNotIn(f'data-queue-person="{linked.pk}"', chosen.json()['watch_people_rows'])
        for person in twins:
            self.assertIn(f'data-queue-person="{person.pk}"', chosen.json()['watch_people_rows'])
        duplicate = {**payload, 'bed': self.beds[2].stable_id, 'revision': chosen.json()['revision']}
        self.assertEqual(self.client.post(seat_url, duplicate).status_code, 409)

    def test_manual_picker_preserves_clerk_access_and_accepts_real_staff_with_admin_role(self):
        board = self.create_board()
        admin = self.schedule_employee('schedule_12', 2, number='Q-admin')
        role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        EmployeeAccess.objects.create(employee=admin, role=role, access_code='qa-housing-admin',
                                      status=EmployeeAccess.Status.ACTIVATED)
        machine = self.schedule_employee('schedule_12', 2, number='@excavator:8162')
        self.assertFalse({admin.pk, machine.pk} & {r['id'] for r in preparation_watch_people(board)})
        self.assertIs(self.search_result(admin, board)['can_pick'], True)
        search_url = reverse('settlement_bed_checkin_people')
        params = {'q': machine.personnel_number, 'preparation': board.pk}
        self.assertNotIn(f'employee:{machine.pk}', {r['id'] for r in self.client.get(search_url, params).json()['results']})
        seat_url = reverse('settlement_preparation_bed', args=[board.pk])
        payload = {'revision': board.revision, 'bed': self.beds[0].stable_id, 'employee': machine.pk}
        self.assertEqual(self.client.post(seat_url, payload).status_code, 409)
        payload['employee'] = admin.pk
        denied = Client()
        session = denied.session
        session['employee_access_id'] = self.timekeeper_access.pk
        session.save()
        self.assertEqual(denied.get(search_url, {'q': admin.personnel_number, 'preparation': board.pk}).status_code, 403)
        self.assertEqual(denied.post(seat_url, payload).status_code, 403)
        placed = self.client.post(seat_url, payload)
        self.assertEqual(placed.status_code, 200)
        self.assertEqual(placed.json()['seat']['id'], admin.pk)

    def test_abk_pairs_watch_seats_and_imports_only_the_selected_watch(self):
        from .current_housing_import import parse_current_housing_workbook
        from .preparation_import import _arrival_rows

        board = self.create_board()
        board.beds = {self.beds[0].stable_id: {'employee': self.person.pk, 'shift': 'night'}}
        board.save(update_fields=['beds'])
        original = list(EmployeeBedOccupancy.objects.values())
        old = self.stay.resident.employee
        for mode, expected in (('current', old), ('next', self.person)):
            with self.subTest(mode=mode):
                result = self.client.get(reverse('settlement_current_housing_export'), {'mode': mode})
                data = b''.join(result.streaming_content)
                book = load_workbook(BytesIO(data))
                self.addCleanup(book.close)
                sheet = book['КИС 5']
                self.assertEqual(sheet['B1'].value, 'КИС 5')
                self.assertIn('Косарев', sheet['B1'].comment.text)
                self.assertIn('Арбузов', sheet['B1'].comment.text)
                self.assertEqual(sheet['S1'].value, '2 места')
                self.assertEqual(sheet['C3'].value, sheet['C4'].value)
                self.assertEqual(sheet['C3'].value, '01А-1')
                self.assertEqual(sheet['J3'].value, self.person.full_name)
                self.assertEqual(sheet['J4'].value, old.full_name)
                self.assertEqual(sheet['J3'].alignment.horizontal, 'left')
                self.assertEqual(sheet['J4'].alignment.horizontal, 'right')
                self.assertEqual(sheet['K3'].value, 'ночь')
                self.assertEqual(sheet['M3'].value, self.position.name)
                self.assertEqual(sheet['N3'].value, 'Копперс')
                self.assertEqual(sheet['O4'].value is not None, mode == 'current')
                self.assertIsNone(sheet['O3'].value)
                self.assertEqual(sheet['Q4'].data_type, 'f')
                self.assertIn('O4:P4', sheet['Q4'].value)
                self.assertEqual([row.name for row in parse_current_housing_workbook(data)], [expected.full_name])
                self.assertEqual([row[0] for row in _arrival_rows(data)], [expected.full_name])
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)
        board.refresh_from_db()
        self.assertEqual(board.beds, {self.beds[0].stable_id: {'employee': self.person.pk, 'shift': 'night'}})

    def test_abk_name_alignment_follows_activation_not_the_download_tab(self):
        from .current_housing_import import parse_current_housing_workbook

        old = self.stay.resident.employee
        url = reverse('settlement_current_housing_export')

        def check(mode, active, selected):
            with self.subTest(mode=mode, active=active.pk):
                result = self.client.get(url, {'mode': mode} if mode else {})
                self.assertEqual(result.status_code, 200)
                data = b''.join(result.streaming_content)
                book = load_workbook(BytesIO(data))
                self.addCleanup(book.close)
                sheet = book['КИС 5']
                for row, employee in ((3, self.person), (4, old)):
                    self.assertEqual(sheet[f'C{row}'].value, '01А-1')
                    cell = sheet[f'J{row}']
                    self.assertEqual(cell.value, employee.full_name)
                    self.assertEqual(cell.alignment.horizontal, 'right' if employee == active else 'left')
                self.assertEqual([row.name for row in parse_current_housing_workbook(data)], [selected.full_name])

        active = self._checked_in_watch(self.person)
        check('', self.person, self.person)
        check('return', self.person, old)
        self._reuse_layout(active)
        draft = HousingPreparation.objects.get(state='draft')
        check('watch', self.person, self.person)
        check('next', self.person, old)
        activate_preparation(board_id=draft.pk, revision=draft.revision, access=self.access,
                             departure_board=f'{active.pk}:{active.revision}')
        check('', old, old)
        check('return', old, self.person)

    def test_abk_keeps_names_as_text_even_if_excel_would_evaluate_them(self):
        board = self.create_board()
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': ''}}
        board.save(update_fields=['beds'])
        Employee.objects.filter(pk=self.person.pk).update(full_name='=1+1')
        result = self.client.get(reverse('settlement_current_housing_export'), {'mode': 'next'})
        book = load_workbook(BytesIO(b''.join(result.streaming_content)))
        self.addCleanup(book.close)
        name = book['КИС 5']['J5']
        self.assertEqual((name.value, name.data_type), ('=1+1', 's'))

    def test_housing_download_filenames_follow_selected_watch_before_and_after_activation(self):
        def check_files(mode, title):
            params = {'mode': mode} if mode else {}
            for route, ext in (('settlement_current_housing_export', 'xlsx'),
                               ('settlement_housing_word_export', 'docx')):
                with self.subTest(mode=mode, extension=ext, title=title):
                    response = self.client.get(reverse(route), params)
                    self.assertEqual(response.status_code, 200)
                    filename = unquote(response['Content-Disposition'].split("''")[-1])
                    self.assertEqual(filename, f'{title}.{ext}')
                    self.assertTrue(b''.join(response.streaming_content))

        current = f'текущее расселение {self.today:%Y-%m-%d}'
        check_files('', current.capitalize())
        board = self.create_board()
        check_files('', f'Вахта Арбузова — {current}')
        check_files('next', f'Вахта Косарева — расселение на заезд {board.arrival_from:%Y-%m-%d}')
        board.arrival_from = self.today - timedelta(days=1)
        board.arrival_until = self.today
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        board.save()
        self._activate(board)
        check_files('', f'Вахта Косарева — {current}')
        check_files('watch', 'Вахта Косарева — план расселения')
        check_files('return', 'Вахта Арбузова — прежние места')

    def test_housing_word_download_follows_selected_watch_without_editing(self):
        url = reverse('settlement_housing_word_export')
        self.assertEqual(Client().get(url).status_code, 403)
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.get(url, {'mode': 'next'}).status_code, 404)
        board = self.create_board()
        current = list(EmployeeBedOccupancy.objects.values())

        def download(params):
            response = self.client.get(url, params)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Content-Type'],
                             'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
            self.assertIn('attachment', response['Content-Disposition'])
            self.assertIn('.docx', response['Content-Disposition'])
            self.assertIn('no-store', response['Cache-Control'])
            document = Document(BytesIO(b''.join(response.streaming_content)))
            self.assertFalse(document.tables)
            for paragraph in document.paragraphs:
                spacing = paragraph.style.paragraph_format
                self.assertEqual((spacing.space_before, spacing.space_after, spacing.line_spacing), (0, 0, 1.0))
            return [paragraph.text for paragraph in document.paragraphs]

        self.assertEqual(download({'mode': 'next'}), ['КИС-5', 'КОМНАТА № 1', 'Нет назначений'])
        other = PhysicalBed.objects.create(
            room=self.beds[0].room, stable_id='KIS5-F1-R01-B2', block='B', position=2,
        )
        board.beds = {
            other.stable_id: {'employee': self.unnumbered.pk, 'shift': 'night'},
            self.beds[0].stable_id: {'employee': self.person.pk, 'shift': 'day'},
        }
        board.save(update_fields=['beds'])
        gap = '\u00a0' * 8 + ' '
        self.assertEqual(download({'mode': 'next'}), [
            'КИС-5', 'КОМНАТА № 1', f'А-1{gap}{self.person.full_name}', f'Б-2{gap}{self.unnumbered.full_name}',
        ])
        self.assertEqual(download({}), ['КИС-5', 'КОМНАТА № 1', f'А-1{gap}Выездов Тестовый Сотрудник'])
        page = self.client.get(reverse('settlement_map'))
        self.assertContains(page, f'href="{url}"')
        self.assertContains(page, f'data-preparation-href="{url}?mode=next"')
        self.assertContains(page, 'aria-label="Скачать список расселения в Word"')
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), current)
        self.assertEqual(HousingPreparation.objects.get(pk=board.pk).beds, board.beds)

    def test_only_confirmed_checkin_starts_first_watch_on_activation(self):
        from users.newcomers import FIRST, NEW, newcomer_labels

        board = self.create_board()
        board.arrival_from = self.today - timedelta(days=1)
        board.arrival_until = self.today
        board.beds = {
            self.beds[0].stable_id: {'employee': self.unnumbered.pk, 'shift': 'night'},
            self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'},
        }
        board.save()
        ids = [self.person.pk, self.unnumbered.pk]
        for employee in (self.person, self.unnumbered):
            employee.hired_at = board.arrival_from
            employee.save(update_fields=['hired_at'])
        self.assertEqual(newcomer_labels(employee_ids=ids), {pk: NEW for pk in ids})
        active = self._activate(board)
        self.assertEqual(active.checkin_stats, {'created': 1, 'conflicts': 1})
        self.assertEqual(newcomer_labels(employee_ids=ids), {self.person.pk: FIRST, self.unnumbered.pk: NEW})

    def test_other_watch_equipment_does_not_override_current_stay(self):
        board = self.create_board()
        machine = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Самосвал QA'),
                                           garage_number='Q-1')
        plan = CrewPlan.objects.create(work_date=board.arrival_from, status=CrewPlanStatus.PREPARATION,
                                       role=self.driver_role, housing_preparation=board)
        CrewPlanSlot.objects.create(plan=plan, equipment=machine, shift_type='night',
                                    employee=self.stay.resident.employee)
        for state in (HousingPreparation.State.DRAFT, HousingPreparation.State.ARCHIVED):
            board.state = state
            board.save(update_fields=['state'])
            fields = self.client.get(reverse('settlement_map_assignments')).json()['beds'][str(self.stay.pk)]
            self.assertNotEqual(fields['shiftLabel'], 'Ночь')
            self.assertNotEqual(fields['workLabel'], str(machine))

    def test_active_watch_equipment_follows_checkin(self):
        self.position.requires_equipment = True
        self.position.save(update_fields=['requires_equipment'])
        board = self.create_board()
        board.arrival_from = self.today - timedelta(days=2)
        board.arrival_until = self.today - timedelta(days=1)
        board.beds = {
            self.beds[1].stable_id: {'employee': self.person.pk, 'shift': ''},
            self.beds[2].stable_id: {'employee': self.unnumbered.pk, 'shift': 'day'},
        }
        board.save()
        machine = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Самосвал QA'),
                                           garage_number='Q-1')
        prepared = CrewPlan.objects.create(work_date=board.arrival_from, status=CrewPlanStatus.PREPARATION,
                                           role=self.driver_role, housing_preparation=board)
        slot = CrewPlanSlot.objects.create(plan=prepared, equipment=machine, shift_type='night',
                                           employee=self.person, secondary_employee=self.unnumbered)
        active = self._activate(board)
        self.assertEqual(active.checkin_stats['created'], 2)
        first, second = [EmployeeBedOccupancy.objects.get(physical_bed=bed) for bed in self.beds[1:]]
        original = list(EmployeeBedOccupancy.objects.order_by('pk').values())

        def snapshot():
            return self.client.get(reverse('settlement_map_assignments')).json()['beds']

        beds = snapshot()
        for stay in (first, second):
            fields = beds[str(stay.pk)]
            self.assertEqual((fields['shiftLabel'], fields['workLabel'], fields['assignmentWarning']),
                             ('Ночь', str(machine), ''))
            card = self.client.get(reverse('settlement_resident_detail', args=[stay.resident_id]))
            work = card.json()['resident']['work_assignment']
            self.assertEqual((work['shift_label'], work['work_label']), ('Ночь', str(machine)))
            self.assertIn('вахты', work['tooltip_shift_label'])
        self.assertTrue(beds[str(self.stay.pk)]['assignmentWarning'])
        excel = self.client.get(reverse('settlement_current_housing_export'))
        book = load_workbook(BytesIO(b''.join(excel.streaming_content)), read_only=True)
        self.addCleanup(book.close)
        self.assertEqual([row[10:12] for row in book['КИС 5'].iter_rows(min_row=5, values_only=True)
                          if row[19] == 'Основная'], [('ночь', str(machine))] * 2)
        slot.shift_type = 'day'
        slot.save(update_fields=['shift_type'])
        self.assertEqual(snapshot()[str(first.pk)]['shiftLabel'], 'День')
        CrewPlanSlot.objects.create(plan=prepared, equipment=machine, shift_type='night', secondary_employee=self.person)
        self.assertEqual(snapshot()[str(first.pk)]['assignmentWarning'], 'Найдено несколько назначений')

        prepared.preparation_transferred_at = timezone.now()
        prepared.save(update_fields=['preparation_transferred_at'])
        daily = CrewPlan.objects.create(work_date=production_work_date(), role=self.driver_role)
        self.assertEqual(snapshot()[str(second.pk)]['shiftLabel'], 'День')
        daily.status, daily.published_at = CrewPlanStatus.PUBLISHED, timezone.now()
        daily.save(update_fields=['status', 'published_at'])
        other = Equipment.objects.create(equipment_type=machine.equipment_type, garage_number='Q-2')
        CrewPlanSlot.objects.create(plan=daily, equipment=other, shift_type='night', employee=self.person)
        beds = snapshot()
        self.assertTrue(beds[str(second.pk)]['assignmentWarning'])
        current = beds[str(first.pk)]
        self.assertEqual((current['shiftLabel'], current['workLabel'], current['assignmentWarning']),
                         ('Ночь', str(other), ''))
        self.assertEqual(list(EmployeeBedOccupancy.objects.order_by('pk').values()), original)

    def test_current_reports_include_watch_checkins_and_keep_occupied_beds(self):
        board = self.create_board()
        board.arrival_from = self.today - timedelta(days=1)
        board.arrival_until = self.today
        actual = self.stay.resident.employee
        board.beds = {
            self.beds[0].stable_id: {'employee': self.unnumbered.pk, 'shift': 'night'},
            self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'},
            self.beds[2].stable_id: {'employee': actual.pk, 'shift': 'day'},
        }
        board.save()
        active = self._activate(board)
        self.assertEqual(active.checkin_stats, {'created': 1, 'conflicts': 2})
        self.assertEqual(self._activate(board).pk, active.pk)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 2)
        word = self.client.get(reverse('settlement_housing_word_export'))
        doc = Document(BytesIO(b''.join(word.streaming_content)))
        lines = [' '.join(p.text.split()) for p in doc.paragraphs]
        self.assertEqual(lines, ['КИС-5', 'КОМНАТА № 1', f'А-1 {actual.full_name}', f'А-2 {self.person.full_name}'])
        copied = self.client.get(reverse('settlement_housing_list_text')).json()['text']
        self.assertEqual([' '.join(line.split()) for line in copied.splitlines()], lines)
        excel = self.client.get(reverse('settlement_current_housing_export'))
        book = load_workbook(BytesIO(b''.join(excel.streaming_content)), read_only=True)
        self.addCleanup(book.close)
        self.assertEqual([(row[22], row[9]) for row in book['КИС 5'].iter_rows(min_row=3, values_only=True)
                          if row[19] == 'Основная'], [
            ('Занято', actual.full_name), ('Занято', self.person.full_name), ('Свободно', 'СВОБОДНО'),
        ])

    def test_copy_list_access_and_empty_plan(self):
        url = reverse('settlement_housing_list_text')
        self.assertEqual(Client().get(url).status_code, 403)
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.get(url, {'mode': 'next'}).status_code, 404)
        board = self.create_board()
        response = self.client.get(url, {'mode': 'next'})
        self.assertEqual(response.json(), {'text': ''})
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotIn('Content-Disposition', response)
        page = self.client.get(reverse('settlement_map'))
        self.assertContains(page, f'data-max-copy-url="{url}"')
        self.assertContains(page, 'Скопировать для МАКС')
        self.assertEqual(HousingPreparation.objects.get(pk=board.pk).beds, board.beds)

    def test_word_and_copy_include_all_floors_and_buildings_even_with_one_floor_selected(self):
        board = self.create_board()
        board.beds = {self.beds[0].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        first = self.beds[0].room.dormitory
        second = Dormitory.objects.create(number='6')
        rooms = [(second, 2, 40), (second, 1, 10), (first, 2, 20), (second, 1, 2), (second, 1, 1)]
        for index, (dormitory, floor, number) in enumerate(rooms, start=1):
            room = PhysicalRoom.objects.create(
                dormitory=dormitory, floor=floor, number=number, capacity=6,
                transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
                corridor_side='left', side_position=index,
            )
            bed = PhysicalBed.objects.create(
                room=room, stable_id=f'KIS{dormitory.number}-R{number}-A1', block='A', position=1,
            )
            if number != 2:
                person = self._employee(f'Жилец комнаты {number}')
                board.beds[bed.stable_id] = {'employee': person.pk, 'shift': 'day'}
        board.save(update_fields=['beds'])
        params = {'mode': 'next', 'floor': '1', 'dormitory': '5'}
        response = self.client.get(reverse('settlement_housing_word_export'), params)
        document = Document(BytesIO(b''.join(response.streaming_content)))
        with patch('settlement.current_housing_export.Document') as word:
            copied = self.client.get(reverse('settlement_housing_list_text'), params)
        word.assert_not_called()
        lines = [p.text for p in document.paragraphs]
        empty = lines.index('КОМНАТА № 2')
        self.assertEqual(copied.json(), {'text': '\n'.join(lines[:empty] + lines[empty + 2:])})
        excel = self.client.get(reverse('settlement_current_housing_export'), params)
        book = load_workbook(BytesIO(b''.join(excel.streaming_content)), read_only=True)
        self.addCleanup(book.close)
        self.assertEqual([row[1] for row in book['КИС 6'].iter_rows(min_row=3, values_only=True) if row[1]],
                         [1, 2, 10, 40])
        self.assertEqual(book['КИС 6']['H3'].value, 'Жилец комнаты 1')
        self.assertEqual(book['КИС 6']['H3'].alignment.horizontal, 'left')
        self.assertEqual(book['КИС 6']['H5'].value, 'СВОБОДНО')
        self.assertEqual(book['КИС 6']['Q1'].value, '1 место')
        self.assertEqual(HousingPreparation.objects.get(pk=board.pk).beds, board.beds)
        self.assertEqual([' '.join(p.text.split()) for p in document.paragraphs], [
            'КИС-5',
            'КОМНАТА № 1', f'А-1 {self.person.full_name}',
            'КОМНАТА № 20', 'А-1 Жилец комнаты 20',
            'КИС-6',
            'КОМНАТА № 1', 'А-1 Жилец комнаты 1',
            'КОМНАТА № 2', 'Нет назначений',
            'КОМНАТА № 10', 'А-1 Жилец комнаты 10',
            'КОМНАТА № 40', 'А-1 Жилец комнаты 40',
        ])

    def test_fill_empty_map_without_calendar_or_checkout(self):
        initial = list(EmployeeBedOccupancy.objects.values())
        board = self.create_board()
        self.assertEqual(board.beds, {})
        self.assertFalse(WatchHousingPlan.objects.exists())
        url = reverse('settlement_preparation_bed', args=[board.pk])
        first = {'revision': board.revision, 'bed': self.beds[0].stable_id, 'employee': self.person.pk, 'shift': 'night'}
        self.assertEqual(Client().post(url, first).status_code, 403)
        response = self.client.post(url, first)
        self.assertEqual(response.status_code, 200, response.content)
        seat = response.json()['seat']
        self.assertEqual(seat['personnel_number'], self.person.personnel_number)
        self.assertEqual((seat['category_label'], seat['position_label']), ('Рабочий', self.position.name))
        self.assertEqual(seat['assignment_label'], '')
        self.assertEqual(self.client.post(url, first).status_code, 409)
        board.refresh_from_db()
        first['revision'] = board.revision
        self.assertEqual(self.client.post(url, {**first, 'bed': self.beds[1].stable_id}).status_code, 409)
        view = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        markup = view.content.decode()
        current, planned = markup.split('<template data-preparation-floors>', 1)
        planned = planned.split('</template>', 1)[0]
        self.assertIn(f'data-preparation-bed="{self.beds[0].stable_id}"', planned)
        self.assertIn(f'data-occupant-name="{self.person.full_name}"', planned)
        self.assertIn(f'data-job-label="{self.position.name}"', planned)
        self.assertNotIn(f'data-occupant-name="{self.person.full_name}"', current)
        for marker in ('settlement-floor-heading', 'data-floor-section', 'data-room-card', 'data-bed-card'):
            self.assertIn(marker, current)
            self.assertIn(marker, planned)
        export = self.client.get(reverse('settlement_current_housing_export'), {'mode': 'next'})
        book = load_workbook(BytesIO(b''.join(export.streaming_content)), read_only=True)
        try:
            rows = list(book['КИС 5'].values)
            self.assertIn((self.person.full_name, 'ночь'), {row[9:11] for row in rows if row[19] == 'Основная'})
        finally:
            book.close()
        self.assertContains(view, 'data-watch-drag')
        self.assertEqual(self.client.post(url, {**first, 'employee': ''}).status_code, 200)
        board.refresh_from_db()
        self.assertEqual(board.beds, {})
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), initial)

    def test_load_reviewed_workbook_and_save_preparation_template(self):
        board = self.create_board()
        original = list(EmployeeBedOccupancy.objects.values())
        url = reverse('next_housing_import')
        preview = self.client.post(url, {
            'action': 'preview', 'as_of': self.today - timedelta(days=30),
            'workbook': SimpleUploadedFile('qa-housing.xlsx', self.workbook()),
        }, follow=True)
        self.assertContains(preview, '<details class="arrival-import__archive" open>')
        self.assertContains(preview, 'Добавить в подготовительную карту')
        reopened = self.client.get(url)
        self.assertContains(reopened, '<details class="arrival-import__archive">')
        self.assertNotContains(reopened, '<details class="arrival-import__archive" open>')
        apply_workbook = {
            'action': 'apply_to_preparation', 'revision': preview.context['draft'].revision,
            'preparation_revision': f'{board.pk}:{board.revision}',
        }
        self.assertContains(self.client.post(url, apply_workbook, follow=True), 'Добавлено в план из Excel: 1')
        board.refresh_from_db()
        expected = {self.beds[0].stable_id: {'employee': self.person.pk, 'shift': 'night'}}
        self.assertEqual(board.beds, expected)
        self.assertContains(self.client.post(url, apply_workbook), 'Подготовительная карта изменилась', status_code=400)
        template_url = reverse('settlement_watch_templates') + '?mode=next'
        defaults = self.client.get(template_url).json()
        response = self.client.post(template_url, {
            'name': defaults['default_name'], 'work_date': defaults['work_date'],
            'preparation_revision': defaults['preparation_revision'],
        }, content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        snapshot = SettlementWatchTemplate.objects.get().snapshot
        self.assertEqual(snapshot['source_kind'], 'next_preparation')
        first_bed = snapshot['rooms'][0]['beds'][0]
        self.assertEqual(first_bed['resident']['employee_id'], self.person.pk)
        board.refresh_from_db()
        self.assertEqual(board.beds, expected)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)

    def extension_upload(self, board, rows, *, headers=None, preparation_id=None, revision=None):
        workbook = Workbook()
        workbook.active.append(headers or ['ФИО', 'Дата окончания продления', 'Согласование', 'Таб. №'])
        for row in rows:
            workbook.active.append(row)
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        if revision is None:
            current = preparation_extension_storage(board).load()
            revision = current.revision if current else ''
        return self.client.post(reverse('next_housing_import'), {
            'action': 'preview_extensions',
            'extension_revision': revision,
            'extension-preparation_id': preparation_id or board.pk,
            'extension-workbook': SimpleUploadedFile('extensions.xlsx', data.getvalue()),
        }, follow=True)

    def test_extension_leave_is_board_scoped_and_reversible_after_excel_replacement(self):
        board = self.create_board()
        current = list(EmployeeBedOccupancy.objects.values())
        person = self._employee('Продлёнов Тестовый Сотрудник', personnel_number='77210')
        rows = [[person.full_name, board.arrival_until, 'согласован', person.personnel_number],
                [self.unnumbered.full_name, 'на вахту', 'согласовано', self.unnumbered.personnel_number]]
        first, second = (bed.stable_id for bed in self.beds[:2])
        board.beds = {first: {'employee': person.pk, 'shift': 'day'},
                      second: {'employee': self.person.pk, 'shift': 'night'}}
        board.save(update_fields=['beds'])
        page = self.extension_upload(board, rows)
        self.assertContains(page, 'data-extension-leave', count=2)
        url = reverse('next_housing_import') + '?source=extensions'
        payload = {'preparation_id': board.pk, 'revision': page.context['extension_review']['revision'],
                   'board_revision': board.revision, 'employee': person.pk, 'action': 'cancel_extension'}
        for bad in ({'employee': self.person.pk}, {'revision': 'stale'}, {'board_revision': -1},
                    {'preparation_id': -1}, {'action': 'restore_extension'}):
            self.assertEqual(self.client.post(url, {**payload, **bad}).status_code, 400)
        with patch('assignments.models.CrewPlanSlot.objects.filter') as slots:
            slots.return_value.filter.return_value.exists.return_value = True
            response = self.client.post(url, payload, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertIn('назначен на технику', response.json()['error'])
        board.refresh_from_db()
        self.assertIn(first, board.beds)
        result = self.client.post(url, payload, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertIn('Койка в плане освобождена', result.json()['message'])
        self.assertIn('Вернуть с межвахты', result.json()['html'])
        board.refresh_from_db()
        self.assertIs(board.arrival_decisions[str(person.pk)]['coming'], False)
        self.assertEqual(board.beds, {second: {'employee': self.person.pk, 'shift': 'night'}})
        self.assertEqual(self.client.post(url, payload).status_code, 400)
        page = self.extension_upload(board, rows)
        self.assertEqual(page.context['extension_review']['counts'], {'off_watch': 1, 'dates': 1})
        mapped = self.client.get(reverse('settlement_map'), {'mode': 'next', 'extension_person': person.pk})
        self.assertIsNone(mapped.context['extension_pick'])
        self.assertEqual(mapped.context['listed_extension_ids'], [self.unnumbered.pk])
        search = self.client.get(reverse('settlement_bed_checkin_people'), {
            'q': person.personnel_number, 'preparation': board.pk,
        }).json()['results']
        self.assertFalse(search[0]['can_pick'])
        self.assertIn('На межвахте', search[0]['pick_reason'])
        self.assertEqual(self.client.post(reverse('settlement_preparation_bed', args=[board.pk]), {
            'employee': person.pk, 'revision': board.revision, 'bed': first,
        }).status_code, 409)
        restore = {**payload, 'action': 'restore_extension', 'board_revision': board.revision}
        self.assertEqual(self.client.post(url, restore).status_code, 400)
        restore['revision'] = page.context['extension_review']['revision']
        page = self.client.post(url, restore, follow=True)
        self.assertContains(page, f'extension_person={person.pk}')
        board.refresh_from_db()
        self.assertNotIn(first, board.beds)
        self.assertNotIn(str(person.pk), board.arrival_decisions)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), current)

    def test_off_watch_without_bed_rejects_duplicate_declined_or_unmatched_extension(self):
        board = self.create_board()
        person = self._employee('Продлёнов Тестовый Сотрудник', personnel_number='77210')
        other = self._employee('Проверков Тестовый Сотрудник', personnel_number='77211')
        duplicate = [other.full_name, board.arrival_until, 'согласован', other.personnel_number]
        rows = [[person.full_name, 'на вахту', 'согласован', person.personnel_number],
                [self.person.full_name, board.arrival_until, 'не согласовано', self.person.personnel_number],
                duplicate, duplicate, ['Нет Такого', '', 'согласован', '']]
        page = self.extension_upload(board, rows)
        self.assertContains(page, 'data-extension-leave', count=1)
        url = reverse('next_housing_import') + '?source=extensions'
        data = {'preparation_id': board.pk, 'revision': page.context['extension_review']['revision'],
                'board_revision': board.revision, 'employee': person.pk, 'action': 'cancel_extension'}
        for pk in (other.pk, self.person.pk, -1):
            self.assertEqual(self.client.post(url, {**data, 'employee': pk}).status_code, 400)
        page = self.client.post(url, data, follow=True)
        self.assertContains(page, 'На межвахте')
        self.assertNotContains(page, 'form="extension-dates"')
        board.refresh_from_db()
        page = self.extension_upload(board, [duplicate])
        self.assertContains(page, 'В новом файле сотрудника нет')
        self.assertContains(page, 'Вернуть с межвахты')
        self.assertEqual(len(page.context['extension_review']['rows']), 1)
        self.assertEqual(board.beds, {})

    def test_extension_editor_changes_local_decision_date_and_flags_without_touching_beds(self):
        board = self.create_board()
        employee = self.person
        assigned = self.unnumbered
        board.beds = {self.beds[1].stable_id: {'employee': assigned.pk, 'shift': 'night'}}
        board.save(update_fields=['beds'])
        current = list(EmployeeBedOccupancy.objects.values())
        page = self.extension_upload(board, [
            [employee.full_name, board.arrival_until, 'не согласовано', employee.personnel_number],
            [assigned.full_name, board.arrival_until, 'согласован', assigned.personnel_number],
        ])
        self.assertContains(page, 'data-ext-edit', count=2)
        self.assertContains(page, 'data-ext-filter="all"')
        self.assertContains(page, f'bed={self.beds[1].stable_id}')
        url = reverse('next_housing_import') + '?source=extensions'
        data = {'preparation_id': board.pk, 'board_revision': board.revision,
                'revision': page.context['extension_review']['revision'],
                'employee': employee.pk, 'index': 0, 'choice': 'stay',
                'action': 'edit_extension', 'end': board.arrival_until.isoformat(), 'confirmed': 'yes'}
        for bad in ({'index': 1}, {'board_revision': -1}, {'confirmed': ''}, {'end': self.today.isoformat()},
                    {'index': 1, 'employee': assigned.pk, 'choice': 'refused'}, {'choice': 'other'}):
            result = self.client.post(url, {**data, **bad}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertEqual(result.status_code, 400, result.content)
        result = self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertIn(f'extension_person={employee.pk}', result.json()['html'])
        self.assertEqual(self.client.post(url, data).status_code, 400)
        review = self.client.get(url).context['extension_review']
        self.assertEqual(review['counts'], {'ready': 1, 'placed': 1})
        self.assertEqual(review['rows'][0]['approval'], 'не согласовано')
        data.update(index=1, employee=assigned.pk, revision=review['revision'],
                    end=(board.arrival_until + timedelta(days=8)).isoformat())
        changed = self.client.post(url, data, follow=True).context['extension_review']
        self.assertEqual(changed['rows'][1]['end'], data['end'])
        page = self.client.post(url, {**data, 'index': 0, 'employee': employee.pk,
                                      'choice': 'pending', 'revision': changed['revision']}, follow=True)
        self.assertFalse(page.context['extension_review']['rows'][0]['listed'])
        self.assertEqual(HousingPreparation.objects.get(pk=board.pk).beds, board.beds)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), current)

    def test_add_extension_without_workbook_and_preserve_existing_bed(self):
        board = self.create_board()
        employee = self.person
        seat = self.beds[1].stable_id
        board.beds = {seat: {'employee': employee.pk, 'shift': 'day'}}
        board.save(update_fields=['beds'])
        url = reverse('next_housing_import') + '?source=extensions'
        page = self.client.get(url)
        self.assertContains(page, 'data-ext-add ')
        data = {'preparation_id': board.pk, 'board_revision': board.revision, 'revision': '',
                'action': 'add_extension', 'employee': employee.pk, 'confirmed': 'yes',
                'end': page.context['extension_window']['watch_end'].isoformat()}
        for bad in ({'preparation_id': -1}, {'board_revision': -1}, {'revision': 'stale'},
                    {'employee': '0'}, {'employee': 'wrong'}, {'confirmed': ''},
                    {'end': ''}, {'end': self.today.isoformat()}):
            result = self.client.post(url, {**data, **bad}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertEqual(result.status_code, 400, result.content)
        result = self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertIn(f'bed={seat}', result.json()['html'])
        review = self.client.get(url).context['extension_review']
        self.assertEqual(review['counts'], {'placed': 1})
        self.assertEqual(review['rows'][0]['end'], data['end'])
        self.assertEqual(review['rows'][0]['person']['id'], employee.pk)
        response = self.client.get(reverse('settlement_current_housing_export'), {'mode': 'next'})
        book = load_workbook(BytesIO(b''.join(response.streaming_content)))
        self.addCleanup(book.close)
        self.assertEqual(book['КИС 5']['P5'].value.date().isoformat(), data['end'])
        self.assertEqual(book['КИС 5']['R5'].value, f"На продлении по {review['rows'][0]['ends_on']:%d.%m.%Y}")
        self.assertEqual(book['КИС 5']['J5'].fill.fgColor.rgb, 'FFFFEB72')
        self.assertEqual(book['КИС 5']['J5'].alignment.horizontal, 'left')
        self.assertIsNone(book['КИС 5']['P6'].value)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        data['revision'] = review['revision']
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(self.client.get(reverse('settlement_map'), {'mode': 'next'}).context['listed_extension_ids'],
                         [employee.pk])
        self.assertEqual(HousingPreparation.objects.get(pk=board.pk).beds, board.beds)

    def test_abk_extension_marks_only_the_extended_watch_even_when_both_rows_name_the_same_person(self):
        from .current_housing_import import parse_current_housing_workbook

        employee = self.stay.resident.employee
        EmployeeBedOccupancy._base_manager.filter(pk=self.stay.pk).update(assignment_type='permanent')
        board = self.create_board()
        board.arrival_from = self.today - timedelta(days=1)
        board.arrival_until = self.today
        board.save()
        through = self.today + timedelta(days=7)
        self.extension_upload(board, [[employee.full_name, through, 'согласован', employee.personnel_number]])
        board.refresh_from_db()
        first, second = [bed.stable_id for bed in self.beds[:2]]
        board.beds = {first: {'employee': employee.pk, 'shift': 'day'}}
        board.save()
        active = self._activate(board)

        def check(mode, home_row):
            with self.subTest(mode=mode, home_row=home_row):
                result = self.client.get(reverse('settlement_current_housing_export'), {'mode': mode})
                payload = b''.join(result.streaming_content)
                book = load_workbook(BytesIO(payload))
                self.addCleanup(book.close)
                sheet = book['КИС 5']
                extended, home = sheet['J3'], sheet[f'J{home_row}']
                self.assertEqual((extended.value, home.value), (employee.full_name, employee.full_name))
                self.assertEqual((extended.alignment.horizontal, home.alignment.horizontal), ('right', 'left'))
                self.assertEqual(extended.fill.fgColor.rgb, 'FFFFEB72')
                self.assertEqual(sheet['R3'].fill.fgColor.rgb, extended.fill.fgColor.rgb)
                self.assertEqual(sheet['R3'].value, f'На продлении по {through:%d.%m.%Y}')
                self.assertEqual(extended.comment.text, sheet['R3'].value)
                self.assertEqual(home.fill.fgColor.rgb, 'FFF8CBAD')
                self.assertIsNone(home.comment)
                self.assertNotIn('продлении', sheet[f'R{home_row}'].value or '')
                self.assertEqual(sheet['P3'].value is None, mode in ('return', 'next'))
                self.assertIsNone(sheet[f'P{home_row}'].value)
                rows = parse_current_housing_workbook(payload)
                expected_bed = '01А-2' if mode == 'next' else '01А-1'
                self.assertEqual([(r.name, r.bed_label, r.interwatch) for r in rows],
                                 [(employee.full_name, expected_bed, False)])

        check('current', 4)
        check('return', 4)
        self._reuse_layout(active)
        draft = HousingPreparation.objects.get(state='draft')
        draft.beds = {second: {'employee': employee.pk, 'shift': 'night'}}
        draft.save()
        stays = list(EmployeeBedOccupancy.objects.values())
        for mode in ('current', 'watch', 'next'):
            check(mode, 6)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), stays)
        for plan in (active, draft):
            self.assertEqual(HousingPreparation.objects.get(pk=plan.pk).beds, plan.beds)

    def test_abk_compact_sheet_shows_draft_period_and_missing_date_from_either_tab(self):
        board = self.create_board()
        room = PhysicalRoom.objects.create(
            dormitory=Dormitory.objects.create(number='6'), floor=1, number=1, capacity=6,
            transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
            corridor_side='left', side_position=1, sex_restriction='male_only',
        )
        original = self.stay.resident.employee
        people = [self.person, self.unnumbered, original]
        for index, person in enumerate(people, 1):
            bed = PhysicalBed.objects.create(room=room, stable_id=f'KIS6-F1-R01-A{index}', block='A', position=index)
            board.beds[bed.stable_id] = {'employee': person.pk, 'shift': 'day'}
        board.save()
        start = board.arrival_until
        end = start + timedelta(days=8)
        self.extension_upload(board, [
            [self.person.full_name, f'{start:%d.%m.%Y} – {end:%d.%m.%Y}', 'согласован', self.person.personnel_number],
            [self.unnumbered.full_name, '', 'согласован', self.unnumbered.personnel_number],
            [original.full_name, end, 'не согласован', original.personnel_number],
        ])
        for mode in ('current', 'next'):
            with self.subTest(mode=mode):
                result = self.client.get(reverse('settlement_current_housing_export'), {'mode': mode})
                book = load_workbook(BytesIO(b''.join(result.streaming_content)))
                self.addCleanup(book.close)
                sheet = book['КИС 6']
                self.assertEqual(sheet['P3'].value, f'На продлении с {start:%d.%m.%Y} по {end:%d.%m.%Y}')
                self.assertEqual(sheet['P5'].value, 'На продлении, дата окончания не указана')
                self.assertIsNone(sheet['N5'].value)
                self.assertIsNone(sheet['P7'].value)
                self.assertEqual(sheet['H7'].fill.fgColor.rgb, 'FFF8CBAD')
                for row in (3, 5):
                    self.assertEqual(sheet[f'H{row}'].fill.fgColor.rgb, 'FFFFEB72')
                    self.assertEqual(sheet[f'P{row}'].fill.fgColor.rgb, 'FFFFEB72')
                    self.assertEqual(sheet[f'H{row}'].comment.text, sheet[f'P{row}'].value)
                for col, expected in (('M', start), ('N', end)):
                    value = sheet[f'{col}3'].value
                    self.assertEqual(value and value.date(), expected if mode == 'next' else None)

    def test_add_extension_preserves_excel_and_blocks_duplicates_and_absences(self):
        board = self.create_board()
        employee = self.unnumbered
        board.arrival_decisions = {str(employee.pk): {'coming': None, 'housing_reason': 'sick'}}
        board.save(update_fields=['arrival_decisions'])
        page = self.extension_upload(board, [[self.person.full_name, '', 'согласован', self.person.personnel_number]])
        url = reverse('next_housing_import') + '?source=extensions'
        data = {'preparation_id': board.pk, 'board_revision': board.revision,
                'revision': page.context['extension_review']['revision'],
                'employee': employee.pk, 'action': 'add_extension', 'confirmed': 'yes',
                'end': board.arrival_until.isoformat()}
        self.assertContains(self.client.post(url, data), 'Больничный', status_code=400)
        self.assertEqual(self.client.post(url, {**data, 'employee': self.person.pk}).status_code, 400)
        board.arrival_decisions = {}
        board.save(update_fields=['arrival_decisions'])
        page = self.client.post(url, data, follow=True)
        self.assertContains(page, f'extension_person={employee.pk}')
        review = page.context['extension_review']
        self.assertEqual(review['counts'], {'dates': 1, 'ready': 1})
        self.assertEqual(review['filename'], 'extensions.xlsx')
        self.assertEqual(review['rows'][1]['end'], data['end'])
        data['revision'] = review['revision']
        page = self.client.post(url, {**data, 'index': 1, 'action': 'remove_extension'}, follow=True)
        data['revision'] = page.context['extension_review']['revision']
        result = self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(result.status_code, 400)
        self.assertIn('Вернуть в список', result.json()['error'])
        self.assertEqual(self.client.get(url).context['extension_review']['counts'], {'dates': 1, 'removed': 1})

    def test_extension_remove_and_recover_preserve_bed_and_off_watch(self):
        board = self.create_board()
        employee = self.person
        away = self.unnumbered
        board.arrival_decisions = {str(away.pk): {'coming': False, 'housing_reason': 'extension_cancelled'}}
        board.beds = {self.beds[1].stable_id: {'employee': employee.pk, 'shift': 'day'}}
        board.save(update_fields=['arrival_decisions', 'beds'])
        page = self.extension_upload(board, [
            [employee.full_name, board.arrival_until, 'согласован', employee.personnel_number],
            [away.full_name, '', 'согласован', ''],
            ['Нет В. Базе', '', 'согласован', ''],
        ])
        url = reverse('next_housing_import') + '?source=extensions'
        self.assertContains(page, 'data-ext-remove', count=3)
        data = {'preparation_id': board.pk, 'board_revision': board.revision,
                'revision': page.context['extension_review']['revision'],
                'employee': employee.pk, 'index': 0, 'action': 'remove_extension'}
        self.assertEqual(self.client.post(url, {**data, 'index': 1}).status_code, 400)
        for index, person in enumerate([employee.pk, away.pk, '']):
            data.update(index=index, employee=person)
            result = self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertIn('data-ext-recover', result.json()['html'])
            self.assertEqual(self.client.post(url, data).status_code, 400)
            review = self.client.get(url).context['extension_review']
            data['revision'] = review['revision']
            self.assertEqual(review['filters'][0][-1], 2 - index)
            self.assertEqual(review['filters'][-1][-1], index + 1)
        self.assertEqual(review['counts'], {'removed': 3})
        self.assertEqual(self.client.get(reverse('settlement_map'), {'mode': 'next'}).context['listed_extension_ids'], [])
        self.assertEqual(self.client.post(url, {**data, 'action': 'restore_extension', 'employee': away.pk}).status_code, 400)
        for index, person in enumerate([employee.pk, away.pk, '']):
            data.update(index=index, employee=person, action='recover_extension')
            review = self.client.post(url, data, follow=True).context['extension_review']
            data['revision'] = review['revision']
        self.assertEqual(review['counts'], {'placed': 1, 'off_watch': 1, 'review': 1})
        saved = HousingPreparation.objects.get(pk=board.pk)
        self.assertEqual(saved.beds, board.beds)
        self.assertEqual(saved.arrival_decisions, board.arrival_decisions)
        page = self.extension_upload(board, [[employee.full_name, '', 'согласован', employee.personnel_number]])
        data.update(index=f'away-{away.pk}', employee=away.pk, action='remove_extension',
                    revision=page.context['extension_review']['revision'])
        review = self.client.post(url, data, follow=True).context['extension_review']
        self.assertEqual(review['counts'], {'dates': 1, 'removed': 1})

    def test_extension_full_watch_saves_only_approved_employee_through_next_fourteenth(self):
        board = self.create_board()
        board.arrival_from = self.today.replace(year=self.today.year + 1, month=12, day=13)
        board.arrival_until = board.arrival_from.replace(day=14)
        board.save(update_fields=['arrival_from', 'arrival_until'])
        page = self.extension_upload(board, [
            [self.person.full_name, 'вахта', 'согласован', self.person.personnel_number],
            [self.unnumbered.full_name, '', 'не согласовано', ''],
        ])
        url = reverse('next_housing_import') + '?source=extensions'
        self.assertContains(page, 'data-ext-full', count=1)
        data = {'preparation_id': board.pk, 'board_revision': board.revision,
                'revision': page.context['extension_review']['revision'],
                'employee': self.person.pk, 'index': 0, 'action': 'full_watch_extension', 'end': '2099-12-31'}
        for bad in ({'index': 1, 'employee': self.unnumbered.pk}, {'board_revision': -1}):
            self.assertEqual(self.client.post(url, {**data, **bad}).status_code, 400)
        self.assertEqual(self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest').status_code, 200)
        saved = self.client.get(url)
        review = saved.context['extension_review']
        self.assertEqual(review['rows'][0]['end'], f'{self.today.year + 2}-01-14')
        self.assertEqual(review['counts'], {'ready': 1, 'declined': 1})
        self.assertNotContains(saved, 'data-ext-full')
        self.assertEqual(self.client.post(url, data).status_code, 400)

    def test_removed_duplicate_excluded_from_matching_and_recovery_restores_conflict(self):
        board = self.create_board()
        employee = self.person
        duplicate = [employee.full_name, '', 'согласован', employee.personnel_number]
        page = self.extension_upload(board, [duplicate, duplicate])
        url = reverse('next_housing_import') + '?source=extensions'
        data = {'preparation_id': board.pk, 'board_revision': board.revision,
                'revision': page.context['extension_review']['revision'],
                'employee': employee.pk, 'index': 1, 'action': 'remove_extension'}
        review = self.client.post(url, data, follow=True).context['extension_review']
        self.assertEqual(review['counts'], {'dates': 1, 'removed': 1})
        self.assertTrue(review['rows'][0]['listed'])
        self.assertFalse(review['rows'][1]['listed'])
        data.update(revision=review['revision'])
        for action in ['full_watch_extension', 'edit_extension']:
            self.assertEqual(self.client.post(url, {**data, 'action': action, 'choice': 'stay'}).status_code, 400)
        review = self.client.post(url, {**data, 'action': 'recover_extension'}, follow=True).context['extension_review']
        self.assertEqual(review['counts'], {'review': 2})
        self.assertFalse(any(row['listed'] for row in review['rows']))

    def test_extension_resolution_and_duplicate_controls_are_scoped_to_a_single_row(self):
        board = self.create_board()
        employee = self.person
        duplicate = [employee.full_name, board.arrival_until, 'согласован', employee.personnel_number]
        page = self.extension_upload(board, [duplicate, duplicate, ['Иванов И.', '', 'согласован', '']])
        url = reverse('next_housing_import') + '?source=extensions'
        data = {'preparation_id': board.pk, 'board_revision': board.revision,
                'revision': page.context['extension_review']['revision'],
                'employee': employee.pk, 'index': 1, 'action': 'ignore_extension'}
        page = self.client.post(url, data, follow=True)
        self.assertEqual(page.context['extension_review']['counts'], {'ready': 1, 'ignored': 1, 'review': 1})
        data.update(revision=page.context['extension_review']['revision'], index=2, employee='', action='link_extension')
        for bad in (employee.pk, 'unknown', 0):
            self.assertEqual(self.client.post(url, {**data, 'linked_employee': bad}).status_code, 400)
        page = self.client.post(url, {**data, 'linked_employee': self.unnumbered.pk}, follow=True)
        review = page.context['extension_review']
        self.assertEqual(review['rows'][2]['person']['id'], self.unnumbered.pk)
        self.assertEqual(review['rows'][2]['name'], 'Иванов И.')
        self.assertEqual(review['rows'][2]['status'], 'dates')
        data.update(revision=review['revision'], index=1, employee=employee.pk, action='unignore_extension')
        page = self.client.post(url, data, follow=True)
        self.assertEqual(page.context['extension_review']['counts'], {'review': 2, 'dates': 1})
        board.refresh_from_db()
        self.assertFalse(board.beds)
        self.assertFalse(board.arrival_decisions)

    def test_extension_excel_is_independent_and_flags_rows_for_review(self):
        board = self.create_board()
        original = list(EmployeeBedOccupancy.objects.values())
        board.beds = {self.beds[1].stable_id: {'employee': self.unnumbered.pk, 'shift': 'day'}}
        board.save(update_fields=['beds'])

        workbook = Workbook()
        workbook.active.append(['ФИО', 'Табельный номер'])
        workbook.active.append([self.person.full_name, self.person.personnel_number])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        url = reverse('next_housing_import')
        arrival = self.client.post(url, {
            'action': 'preview',
            'arrivals': SimpleUploadedFile('arrival.xlsx', data.getvalue()),
        }, follow=True)
        arrival_revision = arrival.context['preparation_queue']['revision']

        employee = self._employee('Продлёнов Тестовый Сотрудник', personnel_number='77210')
        uncertain = self._employee('Неполный Тестовый Сотрудник', personnel_number='77211')
        end = board.arrival_from + timedelta(days=14)
        checked = self.extension_upload(board, [
            ['Продлёнов Т. С.', f'до {end:%d.%m.%y} дней', 'согласован', employee.personnel_number],
            [uncertain.full_name, 'на вахту', 'согласовано', ''],
            [self.person.full_name, end, 'согласован', self.person.personnel_number],
            [self.unnumbered.full_name, end, 'согласован', self.unnumbered.personnel_number],
            ['Отказов Тестовый Сотрудник', end, 'не согласован', ''],
            ['Пробелов', end, 'согласован', ''],
        ])
        self.assertRedirects(checked, url + '?source=extensions')
        self.assertContains(checked, f'extension_person={employee.pk}')
        self.assertContains(checked, 'Показать на карте')
        self.assertNotContains(checked, 'Кто заезжает')
        self.assertEqual(checked.context['preparation_queue']['revision'], arrival_revision)
        self.assertEqual(checked.context['extension_review']['counts'],
                         {'ready': 1, 'dates': 1, 'review': 2, 'placed': 1, 'declined': 1})
        self.assertEqual([(group['status'], len(group['rows'])) for group in checked.context['extension_review']['groups']],
                         [('ready', 1), ('dates', 1), ('review', 2), ('placed', 1), ('declined', 1)])
        first = checked.context['extension_review']['rows'][0]
        self.assertEqual(first['person']['id'], employee.pk)
        self.assertEqual(first['ends_on'], end)
        map_url = reverse('settlement_map')
        mapped = self.client.get(map_url, {'mode': 'next', 'extension_person': employee.pk})
        self.assertEqual(mapped.context['extension_pick']['id'], employee.pk)
        self.assertContains(mapped, 'id="settlement-extension-pick"')
        self.assertContains(mapped, '<b data-preparation-extension-count>4</b>')
        self.assertEqual(set(mapped.context['listed_extension_ids']), {employee.pk, uncertain.pk, self.person.pk, self.unnumbered.pk})
        review = self.client.get(map_url, {'mode': 'next', 'extension_person': uncertain.pk})
        self.assertIsNone(review.context['extension_pick'])
        self.assertContains(checked, 'Укажите дату окончания продления')
        self.assertContains(checked, 'form="extension-dates"', count=1)
        self.assertNotContains(checked, 'Нужно уточнить')
        self.assertContains(checked, 'Сверьте ФИО и табельный номер с карточкой ОУП.')
        self.assertContains(checked, 'Сотрудник уже есть в списке заезда.')
        board.refresh_from_db()
        self.assertEqual(board.beds, {self.beds[1].stable_id: {'employee': self.unnumbered.pk, 'shift': 'day'}})
        self.assertEqual(board.state, HousingPreparation.State.DRAFT)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)

        assign_url = reverse('settlement_preparation_bed', args=[board.pk])
        saved = self.client.post(assign_url, {'revision': board.revision, 'bed': self.beds[2].stable_id,
                                             'employee': employee.pk})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()['seat']['id'], employee.pk)
        repeated = self.client.get(map_url, {'mode': 'next', 'extension_person': employee.pk})
        self.assertIsNone(repeated.context['extension_pick'])
        self.assertIn(employee.pk, repeated.context['listed_extension_ids'])
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)

    def test_extension_dates_save_only_filled_rows_and_preserve_both_maps(self):
        board = self.create_board()
        board.beds = {self.beds[1].stable_id: {'employee': self.unnumbered.pk, 'shift': 'day'}}
        board.save(update_fields=['beds'])
        beds = board.beds.copy()
        current = list(EmployeeBedOccupancy.objects.values())
        other = self._employee('Тестов Второй Сотрудник', personnel_number='77213')
        page = self.extension_upload(board, [
            [self.person.full_name, 'на вахту', 'согласован'],
            [self.unnumbered.full_name, 'по январь', 'согласован'],
            [other.full_name, '', 'согласован'],
        ])
        review = page.context['extension_review']
        first, second, third = [row['date_field'] for row in review['rows']]
        self.assertContains(page, 'Сохранить даты')
        self.assertContains(page, 'Койка уже назначена')
        url = reverse('next_housing_import') + '?source=extensions'
        end = board.arrival_from + timedelta(days=14)
        data = {'action': 'save_extension_dates', 'preparation_id': board.pk, 'revision': review['revision'],
                first: end.isoformat(), second: board.arrival_from.isoformat(), third: ''}
        saved = self.client.post(url, data, follow=True)
        self.assertRedirects(saved, url)
        self.assertContains(saved, 'Даты сохранены')
        self.assertContains(saved, 'Изменить дату', count=2)
        self.assertContains(saved, f'extension_person={self.person.pk}')
        self.assertNotContains(saved, f'extension_person={self.unnumbered.pk}')
        self.assertEqual(saved.context['extension_review']['counts'], {'ready': 1, 'placed': 1, 'dates': 1})
        self.assertContains(self.client.post(url, data), 'Список изменился', status_code=400)
        data = {'action': 'save_extension_dates', 'preparation_id': board.pk,
                'revision': saved.context['extension_review']['revision'], first: board.arrival_from.isoformat()}
        self.assertRedirects(self.client.post(url, data), url)
        reopened = self.client.get(url).context['extension_review']['rows']
        self.assertEqual(reopened[0]['ends_on'], board.arrival_from)
        self.assertEqual(reopened[0]['period'], 'на вахту')
        self.assertIsNone(reopened[2]['ends_on'])
        mapped = self.client.get(reverse('settlement_map'), {'mode': 'next', 'extension_person': self.person.pk})
        self.assertEqual(mapped.context['extension_pick']['id'], self.person.pk)
        board.refresh_from_db()
        self.assertEqual(board.state, HousingPreparation.State.DRAFT)
        self.assertEqual(board.beds, beds)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), current)

    def test_extension_dates_reject_invalid_or_stale_batch_without_partial_save(self):
        board = self.create_board()
        rows = [[self.person.full_name, '', 'согласован'], [self.unnumbered.full_name, '', 'не согласован']]
        review = self.extension_upload(board, rows).context['extension_review']
        url = reverse('next_housing_import') + '?source=extensions'
        field = review['rows'][0]['date_field']
        data = {'action': 'save_extension_dates', 'preparation_id': board.pk, 'revision': review['revision'],
                field: board.arrival_from.isoformat()}
        for invalid in ({field: ''}, {field: '2026-02-31'}, {field: self.today.isoformat()},
                        {f'end_1_{self.unnumbered.pk}': board.arrival_from.isoformat()},
                        {f'end_0_{self.unnumbered.pk}': board.arrival_from.isoformat()},
                        {'preparation_id': board.pk + 1}):
            rejected = self.client.post(url, {**data, **invalid})
            self.assertEqual(rejected.status_code, 400)
            self.assertTrue(rejected.context['extension_error'])
        self.assertEqual(self.client.get(url).context['extension_review']['revision'], review['revision'])
        self.extension_upload(board, rows)
        self.assertContains(self.client.post(url, data), 'Список изменился', status_code=400)
        self.assertEqual(self.client.get(url).context['extension_review']['counts'], {'dates': 1, 'declined': 1})

    def test_extension_import_rejects_stale_board_and_bad_headers_without_losing_review(self):
        board = self.create_board()
        good = [[self.person.full_name, board.arrival_from, 'согласован']]
        initial = self.extension_upload(board, good)
        self.assertEqual(initial.context['extension_review']['counts'], {'ready': 1})
        bad = self.extension_upload(board, good, headers=['ФИО', 'Дата прилёта', 'Должность'])
        self.assertContains(bad, 'Дата окончания продления', status_code=400)
        self.assertEqual(bad.context['extension_review']['counts'], {'ready': 1})
        stale = self.extension_upload(board, good, preparation_id=board.pk + 1)
        self.assertContains(stale, 'Карта следующего заезда изменилась', status_code=400)
        self.assertEqual(stale.context['extension_review']['counts'], {'ready': 1})
        fresh = self.extension_upload(board, good + good)
        self.assertEqual(fresh.context['extension_review']['counts'], {'review': 2})
        self.assertContains(fresh, 'Сотрудник указан несколько раз.', count=2)

    def test_external_data_menu_and_board_required_message(self):
        url = reverse('next_housing_import')
        response = self.client.get(url, {'source': 'choose'})
        for source in ('arrivals', 'previous', 'extensions'):
            self.assertContains(response, f'{url}?source={source}')
        self.assertContains(response, reverse('settlement_current_housing_import'))
        for source in ('arrivals', 'extensions'):
            response = self.client.get(url, {'source': source})
            self.assertContains(response, 'Сначала создайте карту следующего заезда')
            self.assertContains(response, 'Открыть следующий заезд')

    def test_arrival_excel_copies_clear_beds_and_guides_exceptions(self):
        board = self.create_board()
        original = list(EmployeeBedOccupancy.objects.values())
        homonym = self._employee(self.unnumbered.full_name, personnel_number='77003')
        newcomer = self._employee('Новичков Тестовый Сотрудник', personnel_number='77004')

        roster = Workbook()
        roster.active.append(['ФИО', 'Должность', 'Прилёт в Хабаровск'])
        for employee in (self.person, self.unnumbered, newcomer):
            roster.active.append([employee.full_name, self.position.name, board.arrival_from])
        roster_data = BytesIO()
        roster.save(roster_data)
        roster.close()

        previous = load_workbook(BytesIO(self.workbook()))
        for i in (3, 4):
            previous.active[f'J{i}'].fill = PatternFill('solid', fgColor='D9E1F2')
            previous.active[f'Q{i}'] = None
        previous_data = BytesIO()
        previous.save(previous_data)
        previous.close()

        url = reverse('next_housing_import')
        previous_url = url + '?source=previous'
        arrivals_url = url + '?source=arrivals'
        previous_review = self.client.post(previous_url, {
            'action': 'preview',
            'workbook': SimpleUploadedFile('past.xlsx', previous_data.getvalue()),
        }, follow=True)
        self.assertContains(previous_review, 'Загрузить список заезда')
        self.assertNotContains(previous_review, 'Добавить в подготовительную карту')
        self.assertContains(self.client.get(arrivals_url), 'past.xlsx')
        preview = self.client.post(arrivals_url, {
            'action': 'preview',
            'arrivals': SimpleUploadedFile('arrival.xlsx', roster_data.getvalue()),
        }, follow=True)
        self.assertContains(preview, 'Перенести готовые места (1)')
        queue = preview.context['preparation_queue']
        self.assertEqual((queue['total'], queue['remaining'], queue['review_count']), (3, 3, 2))
        self.client.post(previous_url, {
            'action': 'preview',
            'workbook': SimpleUploadedFile('replacement.xlsx', previous_data.getvalue()),
        })
        retained = self.client.get(arrivals_url).context['preparation_queue']
        self.assertEqual(retained['revision'], queue['revision'])
        board.refresh_from_db()
        self.assertEqual(board.beds, {})
        post_data = {
            'action': 'apply_to_preparation', 'revision': queue['revision'],
            'preparation_revision': f'{board.pk}:{board.revision}',
        }
        placed = self.client.post(url, post_data, follow=True)
        self.assertContains(placed, 'Добавлено в план из Excel: 1')
        self.assertTrue(placed.redirect_chain[0][0].endswith('?mode=next#preparation-queue'))
        self.assertEqual(placed.context['preparation_queue']['remaining'], 2)
        board.refresh_from_db()
        self.assertEqual(board.beds[self.beds[0].stable_id]['employee'], self.person.pk)
        self.assertEqual(board.beds[self.beds[0].stable_id]['shift'], '')
        self.assertContains(self.client.post(url, post_data), 'Подготовительная карта изменилась', status_code=400)

        ambiguous = next(row for row in queue['rows'] if row['name'] == self.unnumbered.full_name)
        self.assertEqual({choice['id'] for choice in ambiguous['choices']}, {self.unnumbered.pk, homonym.pk})
        update = {
            'arrival_key': ambiguous['key'], 'arrival_revision': queue['revision'],
            'bed': self.beds[1].stable_id, 'revision': board.revision, 'employee': self.unnumbered.pk,
        }
        seat_url = reverse('settlement_preparation_bed', args=[board.pk])
        self.assertEqual(self.client.post(seat_url, {**update, 'employee': newcomer.pk}).status_code, 409)
        self.assertEqual(self.client.post(seat_url, {**update, 'bed': self.beds[0].stable_id}).status_code, 409)
        response = self.client.post(seat_url, update)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['remaining'], 1)
        self.assertNotIn(self.unnumbered.full_name, response.json()['queue_rows'])
        self.assertIn(newcomer.full_name, response.json()['queue_rows'])
        repeated = self.client.post(seat_url, update)
        self.assertEqual(repeated.status_code, 409)
        self.assertIn('Карта изменилась в другой вкладке', repeated.json()['error'])
        refreshed = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        self.assertEqual(refreshed.context['preparation_queue']['remaining'], 1)
        board.refresh_from_db()
        self.assertEqual(board.state, HousingPreparation.State.DRAFT)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)

    def test_clerk_excludes_and_restores_an_arrival_without_touching_beds(self):
        board = self.create_board()
        outgoing = self.stay.resident.employee
        outgoing.personnel_number = '77008'
        outgoing.save(update_fields=['personnel_number'])
        original_stays = list(EmployeeBedOccupancy.objects.values())
        seat_url = reverse('settlement_preparation_bed', args=[board.pk])
        placed = self.client.post(seat_url, {
            'bed': self.beds[1].stable_id, 'revision': board.revision, 'employee': self.person.pk,
        })
        self.assertEqual(placed.status_code, 200)
        board.refresh_from_db()
        original_beds = board.beds

        workbook = Workbook()
        workbook.active.append(['ФИО', 'Таб. №'])
        workbook.active.append([outgoing.full_name, outgoing.personnel_number])
        workbook.active.append([self.person.full_name, self.person.personnel_number])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        import_url = reverse('next_housing_import') + '?source=arrivals'
        self.client.post(import_url, {
            'action': 'preview', 'arrivals': SimpleUploadedFile('arrivals.xlsx', data.getvalue()),
        })
        queue = preparation_queue(board)
        key = queue['rows'][0]['key']
        decision_url = reverse('settlement_preparation_arrival_decision', args=[board.pk])
        decision = {'key': key, 'revision': queue['revision'], 'action': 'exclude'}
        excluded = self.client.post(decision_url, decision)
        self.assertEqual(excluded.status_code, 200, excluded.content)
        self.assertEqual(excluded.json()['remaining'], 0)
        self.assertIn('Вернуть в список', excluded.json()['queue_rows'])
        self.assertEqual(self.client.post(decision_url, decision).status_code, 409)

        refreshed = self.client.get(reverse('settlement_map'), {'mode': 'next'}).context['preparation_queue']
        self.assertEqual([row['key'] for row in refreshed['excluded']], [key])
        self.assertEqual(refreshed['ready'], [])
        self.assertEqual(self.client.get(import_url).context['already_prepared'], 1)
        self.assertEqual(self.client.post(seat_url, {
            'arrival_key': key, 'arrival_revision': refreshed['revision'],
            'bed': self.beds[2].stable_id, 'revision': board.revision, 'employee': outgoing.pk,
        }).status_code, 409)
        restored = self.client.post(decision_url, {**decision, 'action': 'restore', 'revision': refreshed['revision']})
        self.assertEqual(restored.status_code, 200, restored.content)
        self.assertEqual(restored.json()['remaining'], 1)
        board.refresh_from_db()
        self.assertEqual(board.beds, original_beds)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original_stays)

    def test_queue_profiles_follow_directory_ids_and_keep_excel_separate(self):
        board = self.create_board()
        itr = PersonnelPosition.objects.create(code='qa-itr-queue', name='Инженер QA', settlement_category='itr')
        homonym = self._employee(self.unnumbered.full_name, personnel_position=itr, personnel_number='77003')
        unknown = 'Новая Строка Excel'
        workbook = Workbook()
        workbook.active.append(['ФИО', 'Таб. №', 'Должность'])
        workbook.active.append([self.person.full_name, self.person.personnel_number, 'Должность из файла'])
        workbook.active.append([self.unnumbered.full_name, '', 'Слесарь из Excel'])
        workbook.active.append([unknown, 'QA-987', 'Начальник смены'])
        payload = BytesIO()
        workbook.save(payload)
        workbook.close()
        preview = self.client.post(reverse('next_housing_import') + '?source=arrivals', {
            'action': 'preview', 'arrivals': SimpleUploadedFile('arrivals.xlsx', payload.getvalue()),
        }, follow=True)
        rows = {row['name']: row for row in preview.context['preparation_queue']['rows']}
        linked, ambiguous, missing = rows[self.person.full_name], rows[self.unnumbered.full_name], rows[unknown]
        self.assertEqual(linked['excel_position'], 'Должность из файла')
        self.assertEqual(linked['excel_number'], self.person.personnel_number)
        self.assertFalse(linked['verify_identity'])
        self.assertEqual(linked['employee']['position_label'], self.position.name)
        self.assertEqual(linked['employee']['category_label'], 'Рабочий')
        self.assertTrue(ambiguous['verify_identity'])
        self.assertIsNone(ambiguous['employee'])
        self.assertEqual(ambiguous['excel_position'], 'Слесарь из Excel')
        self.assertEqual({p['id']: p['category_label'] for p in ambiguous['choices']},
                         {self.unnumbered.pk: 'Рабочий', homonym.pk: 'ИТР'})
        self.assertIsNone(missing['employee'])
        self.assertEqual(missing['choices'], [])
        self.assertEqual((missing['excel_number'], missing['excel_position']), ('QA-987', 'Начальник смены'))
        page = self.client.get(reverse('settlement_map'), {'mode': 'next'})
        self.assertContains(page, f'data-queue-position="{self.position.name}"')
        self.assertContains(page, f'data-queue-position="{itr.name}" data-queue-verify="true"')
        self.assertContains(page, 'data-queue-position="В Excel — Начальник смены"')

        # Previously uploaded files only had candidate IDs and normalized job titles.
        storage = preparation_import_storage(board)
        draft = storage.load()
        for row in draft.review['rows']:
            for key in ('excel_number', 'excel_position', 'verify_identity'):
                del row[key]
        storage.save(draft)
        self.person.personnel_position = itr
        self.person.save(update_fields=['personnel_position'])
        equipment = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='QA техника'),
                                             garage_number='Q-1')
        prepared = CrewPlan.objects.create(work_date=board.arrival_from, status=CrewPlanStatus.PREPARATION,
                                           role=self.driver_role, housing_preparation=board)
        current = CrewPlan.objects.create(work_date=self.today, status=CrewPlanStatus.PUBLISHED, role=self.driver_role)
        CrewPlanSlot.objects.create(plan=current, equipment=equipment, shift_type='day', employee=self.person)
        CrewPlanSlot.objects.create(plan=prepared, equipment=equipment, shift_type='night', secondary_employee=self.person)
        with self.assertNumQueries(2):
            profile = preparation_queue(board)['rows'][0]['employee']
        self.assertEqual((profile['id'], profile['category_label'], profile['position_label'], profile['crew_shift_label']),
                         (self.person.pk, 'ИТР', itr.name, 'Ночь'))
        self.assertEqual(storage.load().revision, draft.revision)
        self.assertEqual(board.beds, {})
        search = self.client.get(reverse('settlement_bed_checkin_people'), {'q': self.person.personnel_number})
        self.assertEqual(search.json()['results'][0]['position_label'], itr.name)

    def test_move_and_swap_update_only_the_preparation(self):
        original = list(EmployeeBedOccupancy.objects.values())
        board = self.create_board()
        url = reverse('settlement_preparation_bed', args=[board.pk])
        first, second = [bed.stable_id for bed in self.beds[:2]]
        result = self.client.post(url, {
            'revision': board.revision, 'bed': first, 'employee': self.person.pk, 'shift': 'day',
        }).json()
        result = self.client.post(url, {
            'revision': result['revision'], 'bed': second, 'source_bed': first,
        })
        self.assertEqual(result.status_code, 200, result.content)
        self.assertIsNone(result.json()['source_seat'])
        result = self.client.post(url, {
            'revision': result.json()['revision'], 'bed': first, 'employee': self.incoming_deputy.pk, 'shift': 'night',
        }).json()
        swap = {'revision': result['revision'], 'bed': second, 'source_bed': first}
        result = self.client.post(url, swap)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()['source_seat']['id'], self.person.pk)
        self.assertEqual(self.client.post(url, swap).status_code, 409)
        board.refresh_from_db()
        self.assertEqual(board.beds, {
            first: {'employee': self.person.pk, 'shift': 'day'},
            second: {'employee': self.incoming_deputy.pk, 'shift': 'night'},
        })
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)

    def _activate(self, board):
        return activate_preparation(board_id=board.pk, revision=board.revision, access=self.access)

    def _reuse_layout(self, active, **changes):
        day = active.arrival_until + timedelta(days=28)
        form = self.client.get(reverse('settlement_map')).context['housing_preparation']['setup_form']
        return self.client.post(self.url, {
            **form.initial, 'watch_revision': form.fields['watch_revision'].initial, 'previous_id': active.pk,
            'arrival_from': day, 'arrival_until': day + timedelta(days=1), **changes,
        }, follow=True)

    def test_first_return_preserves_old_place_after_later_relocation(self):
        board = self.create_board()
        first, second, third = [bed.stable_id for bed in self.beds]
        board.arrival_until = production_work_date()
        board.arrival_from = board.arrival_until - timedelta(days=1)
        board.beds = {second: {'employee': self.person.pk, 'shift': 'night'}}
        board.save()
        EmployeeBedOccupancy._base_manager.filter(pk=self.stay.pk).update(ends_at=self.moment + timedelta(days=3))
        active = self._activate(board)
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        url = reverse('settlement_occupancy_create')
        data = {
            'action': 'relocate', 'occupancy_id': self.stay.pk, 'bed_stable_id': third,
            'assignment_type': self.stay.assignment_type,
        }
        warning = self.client.post(url, data, content_type='application/json').json()
        self.assertEqual(warning['code'], 'settlement.manual.shift_unconfirmed')
        moved = self.client.post(url, {**data, 'category_exception': warning['category_exception']},
                                 content_type='application/json')
        self.assertEqual(moved.status_code, 201, moved.json())
        self._reuse_layout(active)
        draft = HousingPreparation.objects.get(state='draft')
        self.assertEqual(draft.incoming_watch_seat, 'a')
        self.assertEqual(draft.beds, {
            first: {'employee': self.stay.resident.employee_id, 'shift': '', 'carried': True},
        })
        self.assertEqual(EmployeeBedOccupancy.objects.get(resident=self.stay.resident).physical_bed, self.beds[2])
        active.refresh_from_db()
        self.assertEqual(set(active.beds), {second})

    def test_legacy_turnover_uses_only_the_interval_immediately_before_the_cut(self):
        board = self.create_board()
        board.activated_at = self.moment
        first, second, third = [bed.stable_id for bed in self.beds]
        prior = self.stay
        for bed, at in zip(self.beds[1:], (self.moment - timedelta(hours=1), self.moment)):
            successor = EmployeeBedOccupancy.objects.create(
                resident=prior.resident, physical_bed=bed, assignment_type=prior.assignment_type,
                settled_by=self.access.employee, starts_at=at,
            )
            EmployeeBedOccupancy._base_manager.filter(pk=prior.pk).update(
                terminated_at=at, replaced_by_occupancy=successor,
            )
            prior = successor
        self.assertEqual(set(_legacy_layout(board)), {second})
        board.activated_at += timedelta(microseconds=1)
        self.assertEqual(set(_legacy_layout(board)), {third})
        board.activated_at -= timedelta(hours=2)
        self.assertEqual(set(_legacy_layout(board)), {first})
        EmployeeBedOccupancy._base_manager.filter(pk=self.stay.pk).update(
            replaced_by_occupancy=None, terminated_at=None,
            ends_at=board.activated_at - timedelta(microseconds=1),
        )
        self.assertEqual(_legacy_layout(board), {})

    def test_turnover_keeps_both_layouts_and_checks_in_each_watch_once(self):
        board = self.create_board()
        day = production_work_date()
        first, second, third = [bed.stable_id for bed in self.beds]
        board.arrival_from = day - timedelta(days=1)
        board.arrival_until = day
        board.beds = {second: {'employee': self.person.pk, 'shift': 'night', 'arrival_key': 'old-key'}}
        board.save()
        old = self.stay.resident.employee
        EmployeeBedOccupancy._base_manager.filter(pk=self.stay.pk).update(ends_at=production_day_bounds(day)[0])
        original = list(EmployeeBedOccupancy.objects.values())
        url = reverse('settlement_housing_list_text')

        def names(mode):
            return self.client.get(url, {'mode': mode}).json()['text']

        def saved_word():
            response = self.client.get(reverse('settlement_housing_word_export'), {'mode': 'watch'})
            document = Document(BytesIO(b''.join(response.streaming_content)))
            return ' '.join(p.text for p in document.paragraphs)

        self.assertIn(old.full_name, saved_word())
        self.assertEqual(names('watch'), '')
        self.assertNotIn(old.full_name, names('current'))
        self.assertIn(self.person.full_name, names('next'))
        self.assertEqual(HousingPreparation.objects.count(), 1)
        active = self._activate(board)
        self.assertIn(self.person.full_name, saved_word())
        self.assertNotIn(old.full_name, saved_word())
        self.assertIn(self.person.full_name, names('watch'))
        self.assertEqual(names('watch'), names('current'))
        self.assertIn(old.full_name, names('return'))
        self.assertNotIn(self.person.full_name, names('return'))
        for route in ['settlement_current_housing_export', 'settlement_housing_word_export']:
            result = self.client.get(reverse(route), {'mode': 'return'})
            data = BytesIO(b''.join(result.streaming_content))
            if route.endswith('word_export'):
                self.assertIn(old.full_name, ' '.join(row.text for row in Document(data).paragraphs))
            else:
                book = load_workbook(data, read_only=True)
                self.assertIn(old.full_name, {row[9] for row in book['КИС 5'].values if row[19] == 'Основная'})
                book.close()
        self.assertContains(self._reuse_layout(active, previous_id=active.pk + 1), 'Вахты изменились')
        self.assertEqual(HousingPreparation.objects.count(), 1)
        self._reuse_layout(active)
        new = HousingPreparation.objects.get(state='draft')
        self.assertEqual(new.incoming_watch_seat, 'a')
        self.assertEqual(new.beds, {first: {'employee': old.pk, 'shift': '', 'carried': True}})
        new.beds = {third: new.beds[first]}
        new.save()
        self.assertIn('А-3', names('next'))
        self.assertNotIn('А-1', names('next'))
        current = activate_preparation(board_id=new.pk, revision=new.revision, access=self.access,
                                       departure_board=f'{active.pk}:{active.revision}')
        self._reuse_layout(current)
        again = HousingPreparation.objects.get(state='draft')
        self.assertEqual(again.incoming_watch_seat, 'b')
        self.assertEqual(again.beds, {second: {'employee': self.person.pk, 'shift': '', 'carried': True}})
        self.assertEqual(again.arrival_decisions, {})
        activate_preparation(board_id=again.pk, revision=again.revision, access=self.access,
                             departure_board=f'{current.pk}:{current.revision}')
        self.assertIn('А-3', names('return'))
        self.assertEqual(list(EmployeeBedOccupancy.objects.filter(pk=self.stay.pk).values()), original)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 4)
        self.assertEqual(EmployeeBedOccupancy.objects.filter(terminated_at__isnull=False).count(), 2)
        self.assertNotIn(old.full_name, names('current'))
        self.assertEqual(names('current').count(self.person.full_name), 1)
        board.refresh_from_db()
        self.assertEqual(board.beds[second]['arrival_key'], 'old-key')

    def _checked_in_watch(self, *people):
        board = self.create_board()
        board.arrival_from = self.today - timedelta(days=1)
        board.arrival_until = self.today
        board.beds = {bed.stable_id: {'employee': person.pk, 'shift': 'day'}
                      for bed, person in zip(self.beds, people)}
        board.save()
        EmployeeBedOccupancy._base_manager.filter(pk=self.stay.pk).update(ends_at=production_day_bounds(self.today)[0])
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        active = self._activate(board)
        self.assertEqual(active.checkin_stats['created'], len(people))
        return active

    def _intervening_watch(self, bed):
        other = HousingPreparation.objects.create(
            state='draft', created_by=self.access, incoming_watch_seat='a', outgoing_watch_seat='b',
            arrival_from=self.today, arrival_until=self.today + timedelta(days=1),
            beds={bed: {'employee': self.stay.resident.employee_id, 'shift': 'night'}},
        )
        return self._activate(other)

    def test_return_after_two_manual_moves_checkout_and_reuse_by_other_watch(self):
        first, second, third = [bed.stable_id for bed in self.beds]
        original = self._checked_in_watch(self.person)
        old_plan = original.beds
        resident = EmployeeBedOccupancy.objects.get(pk=old_plan[first]['watch_stay']).resident
        for target in (second, third):
            stay = EmployeeBedOccupancy.objects.get(resident=resident)
            moved = self.client.post(reverse('settlement_occupancy_create'), {
                'action': 'relocate', 'occupancy_id': stay.pk, 'bed_stable_id': target,
                'assignment_type': 'permanent',
            }, content_type='application/json')
            self.assertEqual(moved.status_code, 201, moved.content)
        url = reverse('settlement_resident_detail', args=[resident.pk])
        card = self.client.get(url).json()['resident']
        saved = self.client.post(url, {
            'revision': card['revision'],
            'stay': {k: card['stay_edit'][k] for k in ('occupancy_id', 'version', 'start', 'end')},
            'checkout': {'confirmed': True, 'reason': '',
                         'at': business_localtime(timezone.now()).strftime('%Y-%m-%dT%H:%M')},
        }, content_type='application/json')
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertFalse(EmployeeBedOccupancy.objects.filter(resident=resident, terminated_at=None).exists())
        other = self._intervening_watch(third)
        self.assertEqual(other.checkin_stats['created'], 1)
        expected = {third: {'employee': self.person.pk, 'shift': '', 'carried': True}}
        preview = self.client.get(reverse('settlement_map')).context['housing_preparation']['returning']
        self.assertEqual(preview.beds, expected)
        self._reuse_layout(other)
        returning = HousingPreparation.objects.get(state='draft')
        self.assertEqual(returning.beds, expected)
        original.refresh_from_db()
        self.assertEqual(original.beds, old_plan)
        activated = activate_preparation(board_id=returning.pk, revision=returning.revision, access=self.access,
                                        departure_board=f'{other.pk}:{other.revision}')
        self.assertEqual(activated.checkin_stats['created'], 1)
        latest = EmployeeBedOccupancy.objects.get(resident=resident, terminated_at=None)
        self.assertEqual(latest.physical_bed, self.beds[2])

    def test_temporary_reuse_preserves_both_employees_permanent_places_after_checkout(self):
        first, second, third = [bed.stable_id for bed in self.beds]
        active = self._checked_in_watch(self.person, self.unnumbered)
        url = reverse('settlement_occupancy_create')
        moved = self.client.post(url, {
            'action': 'relocate', 'occupancy_id': active.beds[first]['watch_stay'], 'bed_stable_id': third,
        }, content_type='application/json')
        self.assertEqual(moved.status_code, 201, moved.content)
        moved_stay = EmployeeBedOccupancy.objects.get(physical_bed=self.beds[2], terminated_at=None)
        second_stay = EmployeeBedOccupancy.objects.get(pk=active.beds[second]['watch_stay'])
        for stay in (moved_stay, second_stay):
            released = self.client.post(url, {
                'action': 'release', 'occupancy_id': stay.pk, 'bed_stable_id': stay.physical_bed.stable_id,
            }, content_type='application/json')
            self.assertEqual(released.status_code, 200, released.content)

        start = timezone.now()
        temporary = EmployeeBedOccupancy.objects.create(
            resident=second_stay.resident, physical_bed=self.beds[2], assignment_type='temporary',
            starts_at=start, settled_at=start, ends_at=start + timedelta(days=2), settled_by=self.access.employee,
        )
        other = self._intervening_watch(first)
        expected = {
            third: {'employee': self.person.pk, 'shift': '', 'carried': True},
            second: {'employee': self.unnumbered.pk, 'shift': '', 'carried': True},
        }
        preview = self.client.get(reverse('settlement_map')).context['housing_preparation']['returning']
        self.assertTrue(EmployeeBedOccupancy.objects.get(pk=temporary.pk).is_active_at(timezone.now()))
        self.assertEqual(preview.beds, expected)
        released = self.client.post(url, {
            'action': 'release', 'occupancy_id': temporary.pk, 'bed_stable_id': third,
        }, content_type='application/json')
        self.assertEqual(released.status_code, 200, released.content)
        self._reuse_layout(other)
        self.assertEqual(HousingPreparation.objects.get(state='draft').beds, expected)

    def test_return_gives_reused_bed_to_last_resident_only_while_room_is_available(self):
        first, second, third = [bed.stable_id for bed in self.beds]
        active = self._checked_in_watch(self.person, self.unnumbered)
        url = reverse('settlement_occupancy_create')
        released = self.client.post(url, {
            'action': 'release', 'occupancy_id': active.beds[second]['watch_stay'],
            'bed_stable_id': second, 'assignment_type': 'permanent',
        }, content_type='application/json')
        self.assertEqual(released.status_code, 200, released.content)
        moved = self.client.post(url, {
            'action': 'relocate', 'occupancy_id': active.beds[first]['watch_stay'],
            'bed_stable_id': second, 'assignment_type': 'permanent',
        }, content_type='application/json')
        self.assertEqual(moved.status_code, 201, moved.content)
        self._intervening_watch(third)

        def preview():
            return self.client.get(reverse('settlement_map')).context['housing_preparation']['returning'].beds

        self.assertEqual(preview(), {second: {'employee': self.person.pk, 'shift': '', 'carried': True}})
        PhysicalRoom.objects.filter(pk=self.beds[1].room_id).update(
            transfer_status=PhysicalRoom.TransferStatus.NOT_TRANSFERRED,
        )
        self.assertEqual(preview(), {})

    def test_return_keeps_both_sides_of_swap_and_ignores_later_watch_moves(self):
        first, second, third = [bed.stable_id for bed in self.beds]
        original = self._checked_in_watch(self.person, self.unnumbered)

        def swap():
            rows = {stay.physical_bed.stable_id: stay.pk
                    for stay in EmployeeBedOccupancy.objects.filter(ends_at=None, terminated_at=None)}
            response = self.client.post(reverse('settlement_occupancy_create'), {
                'action': 'swap', 'first_occupancy_id': rows[first], 'first_bed_id': first,
                'second_occupancy_id': rows[second], 'second_bed_id': second,
            }, content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content)

        swap()
        other = self._intervening_watch(third)
        swap()
        self._reuse_layout(other)
        self.assertEqual(HousingPreparation.objects.get(state='draft').beds, {
            second: {'employee': self.person.pk, 'shift': '', 'carried': True},
            first: {'employee': self.unnumbered.pk, 'shift': '', 'carried': True},
        })
        original.refresh_from_db()
        self.assertEqual(original.beds[first]['employee'], self.person.pk)

    def test_dismissal_frees_draft_and_active_beds_but_keeps_archived_evidence(self):
        board = self.create_board()
        first, second, third = [bed.stable_id for bed in self.beds]
        extra = self._employee('Тестов Действующий Работник')
        board.beds = {first: {'employee': self.person.pk, 'shift': ''},
                      second: {'employee': self.unnumbered.pk, 'shift': ''}}
        board.save()
        Employee._base_manager.filter(pk=self.person.pk).update(
            is_active=False, status=Employee.Status.DISMISSED, dismissed_at=production_work_date(),
        )
        page = self.client.get(reverse('settlement_map'))
        self.assertNotIn(first, page.context['housing_preparation']['draft'].beds)
        board.refresh_from_db()
        self.assertIn(first, board.beds)
        result = self.client.post(reverse('settlement_preparation_bed', args=[board.pk]), {
            'revision': board.revision, 'bed': first, 'employee': extra.pk, 'shift': 'night',
        })
        self.assertEqual(result.status_code, 200)
        board.refresh_from_db()
        self._activate(board)
        Employee._base_manager.filter(pk=extra.pk).update(
            is_active=False, status=Employee.Status.DISMISSED, dismissed_at=production_work_date(),
        )
        page = self.client.get(reverse('settlement_map'))
        self.assertNotIn(first, page.context['housing_preparation']['saved'].beds)
        board.refresh_from_db()
        self.assertEqual(board.beds[first]['employee'], extra.pk)
        self._reuse_layout(board)
        back = HousingPreparation.objects.get(state='draft')
        back.beds = {third: {'employee': self.stay.resident.employee_id, 'shift': ''}}
        back.save()
        self._reuse_layout(self._activate(back))
        self.assertEqual(set(HousingPreparation.objects.get(state='draft').beds), {second})
        board.refresh_from_db()
        self.assertEqual(board.beds[first]['employee'], extra.pk)

    def test_previous_place_does_not_confirm_arrival_without_current_roster(self):
        from assignments.housing_crew import housing_roster
        board = self.create_board()
        employee = self.schedule_employee('schedule_12', 2, number='48016')
        code = self.beds[0].stable_id
        board.beds = {code: {'employee': employee.pk, 'shift': '', 'carried': True}}
        board.save()
        candidates, confirmed = housing_roster(board)
        self.assertIn(employee.pk, candidates)
        self.assertNotIn(employee.pk, confirmed)
        workbook = Workbook()
        workbook.active.append(['ФИО', 'Табельный номер'])
        workbook.active.append([employee.full_name, employee.personnel_number])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        self.client.post(reverse('next_housing_import'), {
            'action': 'preview', 'arrivals': SimpleUploadedFile('arrival.xlsx', data.getvalue()),
        }, follow=True)
        self.assertIn(employee.pk, housing_roster(board)[1])
        board.arrival_decisions = {str(employee.pk): {'coming': False}}
        board.save()
        page = self.client.get(reverse('settlement_map'))
        self.assertNotIn(code, page.context['housing_preparation']['draft'].beds)
        board.arrival_decisions = {}
        board.save()
        Employee._base_manager.filter(pk=employee.pk).update(
            is_active=False, status=Employee.Status.DISMISSED, dismissed_at=production_work_date(),
        )
        page = self.client.get(reverse('settlement_map'))
        draft = page.context['housing_preparation']['draft']
        self.assertFalse(draft.beds)
        self.assertEqual(preparation_queue(draft)['total'], 0)
        self.assertNotIn(employee.pk, housing_roster(board)[1])

    def test_last_watch_extensions_do_not_become_permanent_assignments(self):
        board = self.create_board()
        self.extension_upload(board, [[self.unnumbered.full_name, board.arrival_until, 'согласован',
                                       self.unnumbered.personnel_number]])
        board.refresh_from_db()
        first, second, third = [bed.stable_id for bed in self.beds]
        board.beds = {first: {'employee': self.person.pk, 'shift': 'day'},
                      second: {'employee': self.unnumbered.pk, 'shift': 'night'}}
        board.save()
        self._reuse_layout(self._activate(board))
        outgoing = HousingPreparation.objects.get(state='draft')
        outgoing.beds = {third: {'employee': self.stay.resident.employee_id, 'shift': ''}}
        outgoing.save()
        self._reuse_layout(self._activate(outgoing))
        self.assertEqual(set(HousingPreparation.objects.get(state='draft').beds), {first})

    def test_first_outgoing_watch_uses_its_own_schedule_and_statuses_before_activation(self):
        board = self.create_board()
        staff = self.schedule_employee('schedule_12', 3, number='OUT-101')
        incoming = self.schedule_employee('schedule_12', 1, number='IN-101')
        board.arrival_decisions = {str(incoming.pk): {'coming': None, 'housing_reason': 'study'}}
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        board.save()
        initial = (board.beds, board.revision, board.arrival_decisions)
        original = list(EmployeeBedOccupancy.objects.values())
        url = reverse('settlement_preparation_watch_status', args=[board.pk])
        page = self.client.get(reverse('settlement_map'))
        self.assertContains(page, 'data-live-scope="outgoing"')
        self.assertContains(page, 'data-live-pick')
        self.assertContains(page, 'data-live-list="', count=5)
        self.assertNotContains(page, 'data-live-extensions')
        self.assertContains(page, 'data-watch-extensions data-live-extension-group')
        people = {row['id']: row['live_group'] for row in page.context['unsettled_employees']}
        self.assertEqual(people[staff.pk], 'outside')
        self.assertNotIn(incoming.pk, people)
        self.assertNotIn(self.stay.resident.employee_id, people)
        data = {'scope': 'outgoing', 'employee': staff.pk, 'group': 'outside', 'action': 'sick',
                'revision': page.context['live_revision']}
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        self.assertEqual(self.client.post(url, {**data, 'employee': incoming.pk}).status_code, 409)
        result = self.client.post(url, data)
        self.assertEqual(result.status_code, 200, result.content[:150])
        self.assertEqual(result.json()['group'], 'sick')
        self.assertEqual(self.client.post(url, data).status_code, 409)
        page = self.client.get(reverse('settlement_map'))
        counts = {row['code']: row['count'] for row in page.context['live_lists']}
        self.assertEqual((counts['sick'], counts['study']), (1, 0))
        data.update(revision=page.context['live_revision'], group='sick')
        for action in ('study', 'later', 'defer', 'return'):
            result = self.client.post(url, {**data, 'action': action})
            self.assertEqual(result.status_code, 200)
            data.update(result.json())
        self.assertEqual(data['group'], 'outside')
        board.refresh_from_db()
        self.assertEqual((board.beds, board.revision, board.arrival_decisions), initial)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self._activate(board)
        self.assertIn(self.client.post(url, data).status_code, (404, 409))
        page = self.client.get(reverse('settlement_map'))
        self.assertContains(page, 'data-live-scope="active"')
        counts = {row['code']: row['count'] for row in page.context['live_lists']}
        self.assertEqual((counts['sick'], counts['study']), (0, 1))

    def test_outgoing_suggestions_ignore_next_watch_even_if_schedule_or_roster_disagrees(self):
        board = self.create_board()
        staff = [self.schedule_employee('schedule_12', 3, number=f'OUT-3{i}') for i in range(5)]
        workbook = Workbook()
        workbook.active.append(['ФИО', 'Таб. №'])
        for person in (staff[1], staff[3]):
            workbook.active.append([person.full_name, person.personnel_number])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        self.client.post(reverse('next_housing_import') + '?source=arrivals', {
            'action': 'preview', 'arrivals': SimpleUploadedFile('arrivals.xlsx', data.getvalue()),
        })
        board.refresh_from_db()
        self.extension_upload(board, [[staff[0].full_name, board.arrival_until, 'согласован',
                                       staff[0].personnel_number]])
        board.refresh_from_db()
        board.arrival_decisions = {str(staff[1].pk): {'coming': None, 'housing_reason': 'sick'}}
        board.beds = {self.beds[1].stable_id: {'employee': staff[2].pk, 'shift': 'day'}}
        board.save()
        # A roster covering the handover date does not prove that the employee belongs to this watch.
        with patch('settlement.views.unsettled_current_roster_employees', return_value=Employee.objects.filter(
                pk__in=[self.person.pk, staff[0].pk])):
            page = self.client.get(reverse('settlement_map'))
        live = {row['id']: row['live_group'] for row in page.context['unsettled_employees']}
        self.assertEqual(live[staff[4].pk], 'outside')
        self.assertNotIn(self.person.pk, live)
        self.assertTrue(set(live).isdisjoint(e.pk for e in staff[:4]))
        self.assertEqual(page.context['preparation_queue']['rows'][0]['employee']['id'], staff[3].pk)
        sick = next(group for group in page.context['watch_lists'] if group['code'] == 'sick')
        self.assertEqual([person['id'] for person in sick['people']], [staff[1].pk])
        self.assertEqual(page.context['listed_extension_ids'], [staff[0].pk])
        self.assertEqual(page.context['live_extension_ids'], [])
        self.assertEqual(page.context['active_extension_count'], 0)
        self.assertContains(page, '<b data-watch-extension-count>0</b>')
        self.assertContains(page, '<b data-preparation-extension-count>1</b>')
        self.assertNotContains(page, 'data-live-extensions')
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        url = reverse('settlement_preparation_watch_status', args=[board.pk])
        for person in staff[:4]:
            response = self.client.post(url, {
                'scope': 'outgoing', 'employee': person.pk, 'group': 'outside',
                'action': 'later', 'revision': page.context['live_revision'],
            })
            self.assertEqual(response.status_code, 409)
        board.refresh_from_db()
        self.assertEqual(board.arrival_decisions[str(staff[1].pk)]['housing_reason'], 'sick')

    def test_legacy_active_place_is_separate_from_checkins_and_future_plan(self):
        board = self.create_board()
        busy, source, target = [bed.stable_id for bed in self.beds]
        seat = {'employee': self.person.pk, 'shift': 'day', 'arrival_key': 'keep'}
        board.beds = {source: seat}
        board.state = 'active'
        board.activated_at = self.moment
        board.activated_by = self.access
        board.save()
        active = board
        snapshot = list(EmployeeBedOccupancy.objects.values())
        url = reverse('settlement_preparation_bed', args=[active.pk])
        page = self.client.get(reverse('settlement_map'))
        self.assertContains(page, 'data-active-seat-tools')
        self.assertContains(page, 'data-return-layout')
        self.assertContains(page, 'data-preparation-watch-open')
        self.assertIsNone(page.context['next_map'].pk)
        self.assertFalse(HousingPreparation.objects.filter(state='draft').exists())
        self._reuse_layout(active)
        draft = HousingPreparation.objects.get(state='draft')
        before = draft.beds
        data = dict(scope='active', action='move', source_bed=source, bed=target, revision=active.revision)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        for changes in [{'bed': busy}, {'bed': 'bad'}, {'source_bed': ''}, {'employee': self.person.pk}]:
            self.assertEqual(self.client.post(url, {**data, **changes}).status_code, 409)
        self.assertEqual(self.client.post(reverse('settlement_preparation_bed', args=[draft.pk]), data).status_code, 409)
        result = self.client.post(url, data)
        self.assertEqual(result.status_code, 200, result.content[:150])
        active.refresh_from_db()
        self.assertEqual(active.beds, {target: seat})
        self.assertEqual(self.client.post(url, data).status_code, 409)
        data = dict(scope='active', action='shift', bed=target, shift='night', revision=active.revision)
        self.assertEqual(self.client.post(url, data).status_code, 200)
        active.refresh_from_db()
        self.assertEqual(active.beds[target], {**seat, 'shift': 'night'})
        response = self.client.post(url, dict(scope='active', action='release', bed=target, revision=active.revision))
        self.assertEqual(response.status_code, 200)
        active.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(active.beds, {})
        self.assertEqual(draft.beds, before)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), snapshot)

    def test_active_lists_follow_the_activated_board_and_only_change_its_holds(self):
        board = self.create_board()
        staff = [self.schedule_employee('schedule_12', 2, number=f'T-44{i}') for i in range(5)]
        url = reverse('settlement_preparation_watch_status', args=[board.pk])
        for person, action in zip(staff, ['sick', 'study', 'later', 'defer']):
            result = self.client.post(url, {'employee': person.pk, 'revision': board.revision, 'action': action})
            self.assertEqual(result.status_code, 200, result.content[:120])
            board.refresh_from_db()
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        board.save()
        active = self._activate(board)
        board.refresh_from_db()
        self._reuse_layout(active)
        new = HousingPreparation.objects.get(state='draft')
        snapshot = list(EmployeeBedOccupancy.objects.values())
        page = self.client.get(reverse('settlement_map'))
        counts = {group['code']: group['count'] for group in page.context['live_lists']}
        for reason in ('sick', 'study', 'later', 'defer'):
            self.assertEqual(counts[reason], 1)
        self.assertGreaterEqual(counts['outside'], 1)
        data = {'scope': 'active', 'employee': staff[0].pk, 'action': 'later',
                'group': 'sick', 'revision': active.revision}
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        draft_url = reverse('settlement_preparation_watch_status', args=[new.pk])
        self.assertEqual(self.client.post(draft_url, data).status_code, 404)
        self.assertEqual(self.client.post(url, {**data, 'employee': self.person.pk}).status_code, 409)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200, response.content[:120])
        self.assertEqual(response.json()['group'], 'later')
        self.assertEqual(self.client.post(url, data).status_code, 409)
        active.refresh_from_db()
        self.assertEqual(active.arrival_decisions[str(staff[0].pk)]['housing_reason'], 'later')
        page = self.client.get(reverse('settlement_map'))
        counts = {group['code']: group['count'] for group in page.context['live_lists']}
        self.assertEqual((counts['later'], counts['sick']), (2, 0))
        data.update(revision=active.revision, action='return', group='later')
        self.assertEqual(self.client.post(url, data).json()['group'], 'outside')
        active.refresh_from_db()
        new.refresh_from_db()
        self.assertNotIn(str(staff[0].pk), active.arrival_decisions)
        self.assertFalse(new.arrival_decisions)
        self.assertEqual(active.beds, board.beds)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), snapshot)

    def test_activated_arrivals_return_to_unsettled_and_unidentified_rows_stay_visible(self):
        board = self.create_board()
        person = self.schedule_employee('schedule_12', 2, number='T-431')
        workbook = Workbook()
        workbook.active.append(['ФИО', 'Таб. №'])
        workbook.active.append([person.full_name, person.personnel_number])
        workbook.active.append(['Неопознанный Тестовый Сотрудник', ''])
        data = BytesIO()
        workbook.save(data)
        workbook.close()
        self.client.post(reverse('next_housing_import') + '?source=arrivals', {
            'action': 'preview', 'arrivals': SimpleUploadedFile('arrivals.xlsx', data.getvalue()),
        })
        board.refresh_from_db()
        board.arrival_decisions = {str(person.pk): {'coming': None, 'housing_reason': 'study'}}
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        board.save()
        active = self._activate(board)
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        result = self.client.post(reverse('settlement_preparation_watch_status', args=[active.pk]), {
            'scope': 'active', 'group': 'study', 'action': 'return', 'employee': person.pk, 'revision': active.revision,
        })
        self.assertEqual(result.json()['group'], 'unsettled')
        page = self.client.get(reverse('settlement_map'))
        self.assertContains(page, 'Неопознанный Тестовый Сотрудник')
        self.assertEqual(page.context['unsettled_employee_count'], 2)

    def extension_search(self, board, query, *, link=False, revision=None, client=None, **changes):
        if revision is None:
            current = preparation_extension_storage(board).load()
            revision = current.revision if current else ''
        url = reverse('settlement_extension_people', args=[board.state, board.pk])
        return (client or self.client).get(url, {
            'q': query, 'link': int(link), 'revision': revision, 'board_revision': board.revision, **changes,
        })

    def test_extension_picker_keeps_active_and_next_separate_even_with_an_existing_stay(self):
        board = self.create_board()
        old = self.stay.resident.employee
        Employee.objects.filter(pk=old.pk).update(personnel_number='QA1124')
        old.refresh_from_db()
        # This person is still in the outgoing bed, the new plan assigns him another one.
        seat = self.beds[1].stable_id
        board.beds = {seat: {'employee': old.pk, 'shift': ''}}
        board.save()
        active = self._activate(board)
        self.assertEqual(self.extension_search(board, old.full_name).status_code, 409)
        self._reuse_layout(active)
        future = HousingPreparation.objects.get(state='draft')
        future.arrival_decisions = {str(old.pk): {'coming': None, 'housing_reason': 'sick'}}
        future.save()
        stays = list(EmployeeBedOccupancy.objects.values())
        url = reverse('next_housing_import') + f'?source=extensions&active={active.pk}'
        with patch('settlement.views.preparation_queue', side_effect=AssertionError('unexpected bed selection')):
            page = self.client.get(url)
        self.assertContains(page, 'Продлёнщики · Действующая вахта')
        self.assertContains(page, f'action="{url.replace("&", "&amp;")}"', count=2)
        self.assertContains(self.client.get(reverse('next_housing_import') + '?source=extensions'),
                            'Продлёнщики · Следующий заезд')
        self.assertContains(page, reverse('settlement_extension_people', args=['active', active.pk]))
        self.assertNotContains(page, reverse('settlement_bed_checkin_people'))
        for query in (old.full_name.split()[0], 'QA1124'):
            result = self.extension_search(active, query)
            self.assertEqual(result.status_code, 200)
            self.assertIn('no-store', result['Cache-Control'])
            hit = result.json()['results'][0]
            self.assertEqual(hit['id'], f'employee:{old.pk}')
            self.assertTrue(hit['can_pick'])
        self.assertIn('Больничный', self.extension_search(future, 'QA1124').json()['results'][0]['pick_reason'])
        data = {'action': 'add_extension', 'employee': old.pk, 'confirmed': 'yes',
                'preparation_id': active.pk, 'board_revision': active.revision, 'revision': '',
                'end': page.context['extension_window']['watch_end'].isoformat()}
        def save():
            return self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertIn('Начать работу', save().json()['error'])
        self.assertIsNone(preparation_extension_storage(active).load())
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        saved = save()
        self.assertEqual(saved.status_code, 200, saved.content[:250])
        self.assertIn(f'bed={seat}', saved.json()['html'])
        self.assertEqual(save().status_code, 400)
        self.assertEqual(self.extension_search(active, 'QA1124', revision='').status_code, 409)
        self.assertIn('уже в списке', self.extension_search(active, 'QA1124').json()['results'][0]['pick_reason'])
        mapped = self.client.get(reverse('settlement_map'))
        self.assertEqual(mapped.context['live_extension_ids'], [old.pk])
        self.assertEqual(mapped.context['active_extension_count'], 1)
        self.assertEqual(mapped.context['listed_extension_ids'], [])
        self.assertIsNone(preparation_extension_storage(future).load())
        self.assertEqual(HousingPreparation.objects.get(pk=active.pk).beds, active.beds)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), stays)

    def test_extension_directory_rejects_closed_wrong_or_unreadable_rosters(self):
        board = self.create_board()
        q = self.person.personnel_number
        self.assertEqual(self.extension_search(board, q, client=Client()).status_code, 403)
        self.assertEqual(self.extension_search(board, q, board_revision=0).status_code, 409)
        self.assertEqual(self.extension_search(board, q, revision='old').status_code, 409)
        self.assertEqual(self.extension_search(board, 'x').json()['results'], [])
        for state, pk, expected in [('archived', board.pk, 400), ('active', board.pk, 409),
                                    ('draft', 2**63, 400), ('draft', 'bad', 400)]:
            url = reverse('settlement_extension_people', args=[state, pk])
            self.assertEqual(self.client.get(url, {'q': q, 'board_revision': board.revision,
                                                   'revision': ''}).status_code, expected)
        with patch('settlement.current_housing_draft.CurrentHousingDraftStorage.load', side_effect=OSError):
            self.assertEqual(self.extension_search(board, q, revision='').status_code, 503)
        self.assertIsNone(preparation_extension_storage(board).load())

    def test_extension_picker_and_locked_writes_honour_blocked_or_excluded_people(self):
        from .current_housing_draft import CurrentHousingDraft
        board = self.create_board()
        person = self.person
        page = self.extension_upload(board, [['Неточная Ф.', '', 'согласован', '']])
        url = reverse('next_housing_import') + '?source=extensions'
        revision = page.context['extension_review']['revision']
        data = {'preparation_id': board.pk, 'board_revision': board.revision, 'revision': revision,
                'confirmed': 'yes', 'end': board.arrival_until.isoformat()}
        def blocked(message):
            for link in (False, True):
                hit = self.extension_search(board, person.personnel_number, link=link).json()['results'][0]
                self.assertFalse(hit['can_pick'])
                self.assertIn(message, hit['pick_reason'])
                target = {'action': 'add_extension', 'employee': person.pk} if not link else {
                    'action': 'link_extension', 'employee': '', 'linked_employee': person.pk, 'index': 0}
                rejected = self.client.post(url, {**data, **target}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
                self.assertEqual(rejected.status_code, 400)
                self.assertEqual(rejected.json()['error'], hit['pick_reason'])
        for reason, label in [('sick', 'Больничный'), ('later', 'Заедет позже'), ('study', 'Учебный отпуск'),
                              ('defer', 'Заезд не подтверждён'), ('extension_cancelled', 'межвахте')]:
            board.arrival_decisions = {str(person.pk): {
                'coming': False if reason == 'extension_cancelled' else None, 'housing_reason': reason,
            }}
            board.save()
            blocked(label)
        board.arrival_decisions = {}
        board.save()
        storage = preparation_import_storage(board)
        with storage.locked():
            storage.save(CurrentHousingDraft.from_workbook('', b'', board.arrival_from).with_review({
                'guided': True, 'excluded_keys': ['skip'], 'rows': [
                    {'key': 'skip', 'employee': {'id': person.pk}, 'choices': [], 'verify_identity': False},
                ],
            }))
        blocked('Не заезжает')
        self.assertEqual(preparation_extension_storage(board).load().revision, revision)

    def test_active_extension_link_matches_directory_and_rejects_stale_session(self):
        board = self.create_board()
        board.beds = {self.beds[0].stable_id: {'employee': self.person.pk, 'shift': ''}}
        board.save()
        page = self.extension_upload(board, [['Неизвестный Н.', board.arrival_until, 'согласован', '']])
        active = self._activate(board)
        url = reverse('next_housing_import') + f'?source=extensions&active={active.pk}'
        directory = reverse('settlement_extension_people', args=['active', active.pk])
        self.assertContains(self.client.get(url), directory, count=2)
        person = self.unnumbered
        self.assertTrue(self.extension_search(active, person.personnel_number, link=True).json()['results'][0]['can_pick'])
        data = {'action': 'link_extension', 'employee': '', 'index': 0, 'linked_employee': person.pk,
                'board_revision': active.revision, 'preparation_id': active.pk,
                'revision': page.context['extension_review']['revision']}
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        result = self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(result.status_code, 200, result.content[:240])
        self.assertIn(person.full_name, result.json()['html'])
        self.assertEqual(self.client.get(reverse('settlement_map')).context['live_extension_ids'], [person.pk])
        HousingPreparation.objects.filter(pk=active.pk).update(state='archived')
        self.assertEqual(self.extension_search(active, person.personnel_number).status_code, 409)
        stale = self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(stale.status_code, 409)
        self.assertIn('Вахта изменилась', stale.json()['error'])

    def test_extension_replacement_cannot_erase_intervening_manual_changes(self):
        board = self.create_board()
        rows = [[self.person.full_name, '', 'согласован', self.person.personnel_number]]
        page = self.extension_upload(board, rows)
        revision = page.context['extension_review']['revision']
        data = {'action': 'add_extension', 'employee': self.unnumbered.pk, 'confirmed': 'yes',
                'board_revision': board.revision, 'preparation_id': board.pk, 'revision': revision,
                'end': board.arrival_until.isoformat()}
        self.assertEqual(self.client.post(reverse('next_housing_import') + '?source=extensions', data).status_code, 302)
        stale = self.extension_upload(board, rows, revision=revision)
        self.assertContains(stale, 'Список продлёнщиков изменился', status_code=400)
        self.assertEqual(len(preparation_extension_storage(board).load().review['extensions']), 2)

    def test_active_extensions_are_separate_from_the_next_arrival(self):
        board = self.create_board()
        self.extension_upload(board, [[self.person.full_name, board.arrival_until, 'согласован',
                                       self.person.personnel_number]])
        board.refresh_from_db()
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        board.save()
        active = self._activate(board)
        self._reuse_layout(active)
        draft = HousingPreparation.objects.get(state='draft')
        url = reverse('next_housing_import') + f'?source=extensions&active={active.pk}'
        page = self.client.get(url)
        self.assertContains(page, f'?mode=saved&amp;bed={self.beds[1].stable_id}')
        self.assertEqual(page.context['preparation'].pk, active.pk)
        mapped = self.client.get(reverse('settlement_map'))
        self.assertEqual(mapped.context['active_extension_count'], 1)
        self.assertEqual(mapped.context['live_extension_ids'], [self.person.pk])
        self.assertEqual(mapped.context['listed_extension_ids'], [])
        self.assertContains(mapped, f'?source=extensions&amp;active={active.pk}"')
        data = {'preparation_id': active.pk, 'board_revision': active.revision,
                'revision': page.context['extension_review']['revision'],
                'employee': self.person.pk, 'index': 0, 'action': 'full_watch_extension'}
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        self.assertEqual(self.client.post(url, {**data, 'preparation_id': draft.pk}).status_code, 400)
        result = self.client.post(url, data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(result.status_code, 200, result.content[:180])
        self.assertIn('Вся вахта', result.json()['html'])
        self.assertIsNone(self.client.get(reverse('next_housing_import') + '?source=extensions').context['extension_review'])
        other = self.stay.resident.employee
        self.extension_upload(draft, [[other.full_name, draft.arrival_until, 'согласован', other.personnel_number]])
        draft.refresh_from_db()
        html = self.client.get(reverse('settlement_map')).content.decode()
        current = html.split('data-watch-extensions>', 1)[1].split('</details>', 1)[0]
        incoming = html.split('data-next-extensions>', 1)[1].split('</details>', 1)[0]
        self.assertIn(self.person.full_name, current)
        self.assertNotIn(other.full_name, current)
        self.assertIn(other.full_name, incoming)
        self.assertNotIn(self.person.full_name, incoming)
        draft.beds = {self.beds[2].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        draft.save()
        self._activate(draft)
        self.assertEqual(self.client.post(url, data).status_code, 409)

    def test_toolbar_order_and_incoming_snapshot_survive_watch_switch(self):
        board = self.create_board()
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'night'}}
        board.save()
        active = self._activate(board)
        url = reverse('settlement_map')
        expected = ['Свободные места', 'Вне списка заезда', 'Заезд не подтверждён', 'Нерасселённые',
                    'Внешние жильцы', 'Продлёнщики', 'Больничный', 'Учебный отпуск', 'Заедет позже']

        def check_toolbar(owner):
            response = self.client.get(url)
            self.assertContains(response, 'data-map-mode="saved"', count=1)
            self.assertContains(response, 'data-next-plan ', count=1)
            self.assertContains(response, f'preview_next_plan={owner.state}-{owner.pk}')
            fragment = response.content.decode().split('aria-label="Места и жильцы">', 1)[1].split('</section>', 1)[0]
            panel = parse_html('<div>' + fragment)
            current, incoming = [], []
            for control in panel.children:
                if isinstance(control, str):
                    continue
                attrs = dict(control.attributes)
                button = control.children[0] if control.name == 'div' else control
                label = next((child.strip() for child in button.children if isinstance(child, str) and child.strip()), '')
                if not label:
                    label = next(child.children[0] for child in button.children if getattr(child, 'name', '') == 'span')
                self.assertIn('<b', str(button))
                if 'data-live-extension-group' in attrs or 'data-next-extension-group' in attrs:
                    self.assertIn('<summary', str(control))
                if 'data-vacancy-toggle' in attrs or 'data-external-residents-toggle' in attrs:
                    current.append(label)
                    incoming.append(label)
                elif 'data-live-list' in attrs or 'data-live-extension-group' in attrs or 'data-unsettled-panel-toggle' in attrs:
                    current.append(label)
                else:
                    incoming.append(label)
            self.assertEqual(current, expected)
            self.assertEqual(incoming, current)

        check_toolbar(active)
        former = {'preview_next_plan': f'active-{active.pk}'}
        preview = self.client.get(url, former)
        self.assertContains(preview, 'data-preparation-map')
        self.assertNotContains(preview, self.person.full_name)
        self.assertFalse(HousingPreparation.objects.filter(state='draft').exists())
        self._reuse_layout(active)
        draft = HousingPreparation.objects.get(state='draft')
        draft.beds = {self.beds[2].stable_id: {'employee': self.stay.resident.employee_id, 'shift': 'day'}}
        draft.save()
        check_toolbar(draft)
        self.assertEqual(self.client.get(url, former).status_code, 409)
        key = {'preview_next_plan': f'draft-{draft.pk}'}
        preview = self.client.get(url, key)
        self.assertContains(preview, self.stay.resident.employee.full_name)
        self.assertNotContains(preview, self.person.full_name)
        check_toolbar(self._activate(draft))
        self.assertEqual(self.client.get(url, key).status_code, 409)

    def test_active_tab_keeps_live_controls_alongside_saved_layout(self):
        board = self.create_board()
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'night'}}
        board.save()
        self._activate(board)
        page = self.client.get(reverse('settlement_map'))
        self.assertContains(page, 'data-map-mode="current" aria-pressed="true" data-watch-drop-slot')
        self.assertContains(page, 'data-map-mode="saved" aria-pressed="false"')
        self.assertContains(page, 'План вахты · 1</button>')
        html = page.content.decode()
        current, saved = html.split('data-map-mode-panel="current">')[1].split('data-map-mode-panel="saved" hidden')
        for action in ('data-vacancy-toggle', 'data-unsettled-panel-toggle', 'data-external-residents-toggle',
                       'data-watch-extensions', 'data-settlement-search', 'data-bed-id='):
            self.assertIn(action, current)
        self.assertIn(self.stay.resident.employee.full_name, current)
        self.assertIn(self.person.full_name, saved.split('data-map-mode-panel="next"')[0])

    def test_backfill_active_watch_requires_control_preserves_existing_and_never_undoes_checkout(self):
        board = self.create_board()
        busy, vacant, third = [bed.stable_id for bed in self.beds]
        board.beds = {busy: {'employee': self.stay.resident.employee_id, 'shift': ''},
                      vacant: {'employee': self.person.pk, 'shift': 'night'},
                      third: {'employee': self.unnumbered.pk, 'shift': ''}}
        board.arrival_decisions = {str(self.unnumbered.pk): {'coming': None, 'housing_reason': 'sick'}}
        board.state = 'active'
        board.activated_at = self.moment
        board.activated_by = self.access
        board.save()
        self.assertContains(self.client.get(reverse('settlement_map')), 'Заселить по плану')
        original = EmployeeBedOccupancy.objects.filter(pk=self.stay.pk).values().get()
        url = reverse('settlement_preparation_activate', args=[board.pk])
        data = dict(revision=board.revision, confirm=1, action='check_in_active')
        self.client.post(url, data)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 1)
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        for changes in [{'revision': board.revision + 1}, {'confirm': ''}]:
            self.client.post(url, {**data, **changes})
            self.assertEqual(EmployeeBedOccupancy.objects.count(), 1)
        self.assertRedirects(self.client.post(url, data), reverse('settlement_map'))
        board.refresh_from_db()
        self.assertEqual(board.activated_at, self.moment)
        self.assertEqual(EmployeeBedOccupancy.objects.filter(pk=self.stay.pk).values().get(), original)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 2)
        stay = EmployeeBedOccupancy.objects.get(resident__employee=self.person)
        self.assertEqual((stay.work_shift, stay.physical_bed_id), ('night', self.beds[1].pk))
        self.assertEqual(board.beds[vacant]['watch_stay'], stay.pk)
        self.assertNotIn('watch_managed', board.beds[busy])
        self.assertNotIn('watch_stay', board.beds[third])
        stay.terminated_at = timezone.now()
        stay.save(update_fields=['terminated_at'])
        self.client.post(url, {**data, 'revision': board.revision})
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 2)
        self.assertNotIn(self.person.full_name, self.client.get(reverse('settlement_housing_list_text')).json()['text'])
        doc = self.client.get(reverse('settlement_housing_word_export'))
        text = ' '.join(p.text for p in Document(BytesIO(b''.join(doc.streaming_content))).paragraphs)
        self.assertNotIn(self.person.full_name, text)

    def test_reserved_bed_and_duplicate_people_are_not_checked_in(self):
        from .models import SettlementBedReserve

        board = self.create_board()
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'},
                      self.beds[2].stable_id: {'employee': self.unnumbered.pk, 'shift': ''},
                      self.beds[0].stable_id: {'employee': self.unnumbered.pk, 'shift': ''}}
        board.save()
        SettlementBedReserve.objects.create(physical_bed=self.beds[1], created_by_access=self.access)
        active = self._activate(board)
        self.assertEqual(active.checkin_stats, {'conflicts': 3})
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 1)

    def test_activation_rolls_back_whole_switch_on_unexpected_failure(self):
        board = self.create_board()
        board.beds = {self.beds[1].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        board.save()
        with patch('settlement.watch_activation._record', side_effect=RuntimeError('test')):
            with self.assertRaises(RuntimeError):
                self._activate(board)
        board.refresh_from_db()
        self.assertEqual(board.state, 'draft')
        self.assertIsNone(board.activated_at)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 1)

    def test_activation_requires_confirmation_and_preserves_cohabitants(self):
        board = self.create_board()
        self.client.post(reverse('settlement_preparation_bed', args=[board.pk]), {
            'revision': board.revision, 'bed': self.beds[0].stable_id, 'employee': self.person.pk, 'shift': 'day',
        })
        board.refresh_from_db()
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)
        url = reverse('settlement_preparation_activate', args=[board.pk])
        self.assertContains(self.client.post(url, {'revision': board.revision}, follow=True), 'Подтвердите активацию карты')
        original = list(EmployeeBedOccupancy.objects.values())
        response = self.client.post(url, {'revision': board.revision, 'confirm': 1}, follow=True)
        self.assertContains(response, 'Вахта №2 · Косарев действует')
        board.refresh_from_db()
        self.assertEqual(board.state, HousingPreparation.State.ACTIVE)
        self.assertEqual(list(EmployeeBedOccupancy.objects.values()), original)

from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from core.production_time import production_day_bounds, production_work_date
from shifts.models import EmployeeShift, WatchPeriod
from users.models import AdminActionLog, Employee, WatchComposition, WorkSchedule

from . import test_deputy_planning_views as planning
from .crew_watch_swap import SWAP_ACTION
from .deputy_views import build_crew_plan_payload
from .models import CrewOffEquipment, CrewPlan, CrewPlanSlot, EquipmentAssignment, OffEquipmentStatus
from .off_equipment import clear_assigned_reserves, off_equipment_on


class ReserveTests(TestCase):
    # The same live primary seat, idle second truck and deputy session as the placement tests.
    create_employee_with_access = planning.DeputyPlanningViewTests.create_employee_with_access
    authenticate = planning.DeputyPlanningViewTests.authenticate
    create_draft = planning.DeputyPlanningViewTests.create_draft
    publish = planning.DeputyPlanningViewTests.publish

    def setUp(self):
        planning.DeputyPlanningViewTests.setUp(self)
        self.day = production_work_date()
        self.url = reverse('deputy_off_equipment') + '?status=reserve'
        self.fitter = self.worker('Соловьёв Алексей Олегович')
        self.backup, _ = self.create_employee_with_access(
            'Резервов Борис Юрьевич', self.driver_role, phone='+79000000599',
            access_code='217709', position='Водитель самосвала',
        )

    def worker(self, name, job='Слесарь', brigade=3, **kwargs):
        return Employee.objects.create(
            full_name=name, position=job, work_schedule=WorkSchedule.objects.get(code='schedule_12'),
            brigade_number=brigade, status=Employee.Status.ACTIVE, is_active=True, **kwargs,
        )

    def read(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response.context['reserve_board']

    def post(self, board, worker, **overrides):
        row = next((p for p in board['people'] if p['id'] == worker.pk), {})
        data = dict(work_date=self.day.isoformat(), employee_id=worker.pk, expected_version=row.get('version', ''),
                    reserve_token=board['token'], status='cleared' if row.get('reserved') else 'reserve')
        return self.client.post(self.url, {**data, **overrides}, headers={'X-Reserve-Action': '1'})

    def change(self, board, worker, **overrides):
        response = self.post(board, worker, **overrides)
        self.assertEqual(response.status_code, 200, response.content[:250])
        return response.json()['board']

    def reserved(self, person, after=0):
        return off_equipment_on(self.day + timedelta(days=after), employee_ids=[person.pk]).filter(
            status=OffEquipmentStatus.RESERVE,
        ).exists()

    def test_explicit_any_profession_reload_undo_and_two_separate_downloads(self):
        other = self.worker('Чужой Дежурный', brigade=1)
        standby = self.worker('Занятый Работой')
        shift = EmployeeShift.objects.create(employee=standby, shift_type='day', opened_at=timezone.now())
        suspended = self.worker('Отстранённый Работник')
        CrewOffEquipment.objects.create(employee=suspended, work_date=self.day, status=OffEquipmentStatus.SUSPENDED)
        excluded = (standby, self.driver, other, suspended)
        board = self.read()
        self.assertEqual({p['id'] for p in board['people']}, {self.backup.pk, self.fitter.pk})
        self.assertFalse(any(row['reserved'] for row in board['people']))
        for person in excluded:
            self.assertEqual(self.post(board, person).status_code, 409)
        updated = self.change(board, self.fitter, shift_type='night', location='Кабина')
        self.assertEqual(self.post(board, self.fitter).status_code, 409)
        self.assertEqual(updated['people'], self.read()['people'])
        entry = CrewOffEquipment.objects.get(employee=self.fitter)
        self.assertEqual((entry.status, entry.shift_type, entry.location), ('reserve', '', ''))
        self.assertTrue(self.reserved(self.fitter, 1))
        self.assertEqual(updated['status_cards'][2]['count'], 1)
        self.assertNotIn('shift', updated['people'][0])
        self.assertNotIn('equipment', updated['people'][0])
        xlsx = self.client.get(updated['excel_url'])
        book = load_workbook(BytesIO(xlsx.content))
        self.assertEqual(list(book.active.values)[2:], [('Слесарь', 'Соловьёв А.О.')])
        image = self.client.get(updated['max_url']).json()
        self.assertEqual(image['reserve'], [{'profession': 'Слесарь', 'names': ['Соловьёв А.О.']}])
        self.assertEqual(image['rows'], [])
        self.change(updated, self.fitter)
        self.assertFalse(self.reserved(self.fitter))
        self.assertEqual(self.client.get(updated['max_url']).status_code, 409)
        self.assertFalse(CrewPlan.objects.exists())
        self.assertFalse(CrewPlanSlot.objects.exists())
        self.assertEqual(EquipmentAssignment.objects.get(), self.original_assignment)
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_employee_sheet_matches_deputy_export_without_management_fields(self):
        namesake = self.worker('Соловьёв Аркадий Олегович')
        board = self.change(self.read(), self.fitter)
        board = self.change(board, namesake)
        board = self.change(board, self.backup)
        expected = self.client.get(board['max_url']).json()['reserve']
        self.assertEqual(expected[1]['names'], ['Соловьёв А.О.', 'Соловьёв А.О.'])
        for name in ('crew_viewer', 'crew_viewer_history'):
            sheet = self.client.get(reverse(name))
            self.assertEqual(sheet.status_code, 200)
            self.assertEqual(sheet.context['reserve'], expected)
            self.assertEqual(sheet.context['reserve_count'], 3)
            self.assertContains(sheet, 'id="reserve-title"', count=1)
            for value in (self.fitter.full_name, self.backup.phone, board['token'], 'Найти замену'):
                self.assertNotContains(sheet, value)
        self.assertFalse(CrewPlan.objects.exists())

    def test_return_after_closed_shift_matches_reserve_and_keeps_history(self):
        start, _ = production_day_bounds(self.day)
        closed = start + timedelta(hours=2)
        EmployeeShift.objects.create(employee=self.backup, equipment=self.truck_2, shift_type='day',
                                     workplace_code='driver', opened_at=start, closed_at=closed)
        with patch('django.utils.timezone.now', return_value=closed + timedelta(minutes=10)):
            before = self.client.get(reverse('crew_viewer'))
            self.assertContains(before, 'Резервов Б.Ю.')
            self.change(self.read(), self.backup)
            current = self.client.get(reverse('crew_viewer'))
            self.assertContains(current, 'Резервов Б.Ю.', count=1)
            self.assertEqual(current.context['count'], before.context['count'])
            self.assertEqual(current.context['reserve_count'], 1)
            day = self.client.get(reverse('crew_viewer_history'))
            self.assertEqual(day.context['reserve'], current.context['reserve'])
            self.assertContains(day, '07:00 – 09:00')
            opened = next(e for e in day.context['activity'].events if e['kind'] == 'open')
            during = self.client.get(reverse('crew_viewer_history'), {'at': opened['key']})
            self.assertEqual(during.context['reserve_count'], 0)

    def test_period_limit_actual_handover_and_past_status(self):
        composition = WatchComposition.objects.create(code='watch_qa', name='Состав для проверки')
        self.fitter = self.worker('Сотрудник Списка', watch_composition=composition)
        WatchPeriod.objects.create(name='Период', watch_composition=composition, starts_on=self.day,
                                   ends_on=self.day + timedelta(days=2))
        self.change(self.read(), self.fitter)
        self.assertTrue(self.reserved(self.fitter, 2))
        self.assertFalse(self.reserved(self.fitter, 3))
        clear_assigned_reserves(self.day + timedelta(days=1), [self.fitter.pk], self.deputy)
        self.assertFalse(self.reserved(self.fitter, 1))
        self.assertTrue(self.reserved(self.fitter))
        AdminActionLog.objects.create(action='Новая вахта', action_code=SWAP_ACTION,
                                      object_type='HousingPreparation', object_id='42')
        self.assertFalse(self.reserved(self.fitter))
        self.assertFalse(any(row['reserved'] for row in self.read()['people']))

    def test_extension_expires_or_is_withdrawn_and_another_watch_is_read_only(self):
        extended = self.worker('Продление Вахты', brigade=1)
        term = SimpleNamespace(extension_end=self.day + timedelta(days=1))
        with patch('assignments.deputy_scope._deputy_extensions', return_value={extended.pk: term}):
            board = self.change(self.read(), extended)
            self.assertTrue(self.reserved(extended, 1))
            self.assertFalse(self.reserved(extended, 2))
            self.assertTrue(next(p['extension'] for p in board['people'] if p['id'] == extended.pk))
        self.assertFalse(self.reserved(extended))
        self.assertNotIn(extended.pk, {p['id'] for p in self.read()['people']})
        with patch('assignments.crew_permissions.PlacementWatches.can_edit_current', return_value=False):
            self.assertEqual(self.post(board, self.fitter).status_code, 403)
            self.assertEqual(self.client.get(board['excel_url']).status_code, 403)
            self.assertFalse(self.read())

    def test_replace_fitter_only_with_same_profession_confirm_and_rollback(self):
        original = self.worker('Слесарь Дневной')
        duty = CrewOffEquipment.objects.create(employee=original, work_date=self.day, status='other_work',
                                                shift_type='day', location='Ремонтная площадка')
        board = self.change(self.read(), self.fitter)
        option = next(row for row in board['replacements'] if not row['url'])
        self.assertEqual(option['candidates'], [self.fitter.pk])
        action = {'status': 'other_work', 'replacement_id': option['id']}
        self.assertEqual(self.post(board, self.backup, **action).status_code, 409)
        duty.refresh_from_db()
        self.assertEqual(duty.status, 'other_work')
        self.change(board, self.fitter, **action)
        duty.refresh_from_db()
        self.assertEqual(duty.status, 'cleared')
        assigned = CrewOffEquipment.objects.get(employee=self.fitter)
        self.assertEqual((assigned.status, assigned.shift_type, assigned.location),
                         ('other_work', 'day', 'Ремонтная площадка'))
        self.assertFalse(self.reserved(self.fitter))
        self.assertFalse(CrewPlanSlot.objects.exists())

    def test_replacement_is_guarded_reserve_until_publication(self):
        board = self.change(self.read(), self.backup)
        option = next(row for row in board['replacements'] if row['url'])
        self.assertIn(f'replace_person={self.driver.pk}', option['url'])
        self.assertEqual(option['candidates'], [self.backup.pk])
        self.assertEqual(option['shift'], 'day')
        self.assertFalse(CrewPlan.objects.exists())
        draft = self.create_draft()
        payload = build_crew_plan_payload(draft, deputy=self.deputy)
        self.assertTrue(next(p['is_reserve'] for p in payload['employees'] if p['id'] == self.backup.pk))
        data = dict(plan_id=draft.pk, employee_id=self.backup.pk, expected_version=draft.version,
                    equipment_id=self.truck_1.pk, shift_type='day', replace_person=self.driver.pk,
                    replace_date=self.day.isoformat())
        url = reverse('deputy_mining_manager_slot')
        for change in ({'replace_person': self.backup.pk}, {'replace_date': '2000-01-01'}, {'position': 'secondary'}):
            self.assertEqual(self.client.post(url, {**data, **change}, content_type='application/json').status_code, 400)
        self.change(self.read(), self.backup)
        self.assertEqual(self.client.post(url, data, content_type='application/json').status_code, 400)
        self.assertEqual(draft.slots.get(equipment=self.truck_1, shift_type='day').employee_id, self.driver.pk)
        self.change(self.read(), self.backup)
        response = self.client.post(url, data, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content[:230])
        self.assertTrue(self.reserved(self.backup))
        self.assertTrue(next(p['pending'] for p in self.read()['people'] if p['id'] == self.backup.pk))
        self.assertEqual(self.client.get(reverse('crew_viewer')).context['reserve_count'], 1)
        draft.refresh_from_db()
        self.publish(draft)
        self.assertFalse(self.reserved(self.backup))
        self.assertFalse(self.reserved(self.backup, 1))
        self.assertEqual(self.client.get(reverse('crew_viewer')).context['reserve_count'], 0)
        draft.refresh_from_db()
        history = self.client.get(reverse('crew_viewer_history'))
        events = [event for event in history.context['activity'].events if event.get('category') == 'reserve']
        self.assertEqual([event['kind'] for event in events], ['reserve', 'reserve_end', 'reserve', 'reserve_end'])
        self.assertEqual(events[-1]['moment'], draft.published_at)
        before = self.client.get(reverse('crew_viewer_history'), {'at': events[-2]['key']})
        after = self.client.get(reverse('crew_viewer_history'), {'at': events[-1]['key']})
        self.assertEqual(before.context['reserve_count'], 1)
        self.assertEqual(after.context['reserve_count'], 0)

    def test_old_daily_reserve_does_not_spill_into_another_day(self):
        CrewOffEquipment.objects.create(employee=self.fitter, work_date=self.day, status='reserve', shift_type='night')
        self.assertTrue(self.reserved(self.fitter))
        self.assertFalse(self.reserved(self.fitter, 1))

    def test_only_confirmed_current_arrivals_even_when_two_maps_share_a_date(self):
        current, future, incoming, _, access, _ = planning.DeputyPlanningViewTests.housing_workspaces(self)
        self.authenticate(self.client, access)
        current.arrival_decisions = {
            str(self.fitter.pk): {'coming': True}, str(incoming.pk): {'coming': True},
            str(self.backup.pk): {'coming': False},
        }
        current.save(update_fields=['arrival_decisions'])
        unconfirmed = self.worker('Без Подтверждения')
        board = self.read()
        self.assertIn('Арбузов', board['watch_name'])
        self.assertEqual([person['id'] for person in board['people']], [self.fitter.pk])
        for person in (unconfirmed, self.backup, incoming):
            self.assertEqual(self.post(board, person).status_code, 409)
        updated = self.change(board, self.fitter)
        self.assertEqual(updated['status_cards'][2]['count'], 1)
        self.authenticate(self.client, self.deputy_access)
        self.assertEqual(self.post(updated, self.fitter).status_code, 403)
        published = CrewPlan.objects.create(work_date=self.day, role=self.driver_role, status='published',
                                             published_at=timezone.now())
        public_report = reverse('deputy_mining_manager_export', args=[published.pk])
        self.assertEqual(self.client.get(public_report, {'format': 'image'}).json()['reserve'], [])
        preparation = self.client.get(self.url, {'status': 'reserve', 'housing': future.pk})
        self.assertFalse(preparation.context['reserve_board'])
        self.assertNotContains(preparation, self.fitter.full_name)
        self.assertTrue(self.reserved(self.fitter))

    def test_carried_partner_cannot_be_taken_from_unopened_vehicle_tab(self):
        plan = CrewPlan.objects.create(
            work_date=self.day - timedelta(days=1), role=self.driver_role, status='published',
            published_at=timezone.now() - timedelta(days=1),
        )
        CrewPlanSlot.objects.create(plan=plan, equipment=self.truck_1, shift_type='day',
                                    employee=self.driver, secondary_employee=self.backup)
        self.assertNotIn(self.backup.pk, {p['id'] for p in self.read()['people']})
        response = self.client.post(reverse('deputy_off_equipment'), {
            'employee_id': self.backup.pk, 'work_date': self.day, 'status': 'reserve',
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(CrewPlan.objects.filter(work_date=self.day).exists())
        self.assertFalse(self.reserved(self.backup))

    def test_stale_open_shift_blocks_replace_without_touching_either_person(self):
        board = self.change(self.read(), self.backup)
        self.assertTrue(board['replacements'])
        draft = self.create_draft()
        shift = EmployeeShift.objects.create(employee=self.driver, equipment=self.truck_1, shift_type='day',
                                             opened_at=timezone.now())
        response = self.client.post(reverse('deputy_mining_manager_slot'), dict(
            plan_id=draft.pk, employee_id=self.backup.pk, expected_version=draft.version,
            equipment_id=self.truck_1.pk, shift_type='day', replace_person=self.driver.pk,
            replace_date=self.day.isoformat(),
        ), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.reserved(self.backup))
        self.assertEqual(draft.slots.get(equipment=self.truck_1, shift_type='day').employee_id, self.driver.pk)
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertEqual(EquipmentAssignment.objects.get(), self.original_assignment)

from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse

from . import test_housing_watch as watches
from .models import EmployeeBedOccupancy as Stay, SettlementPlacementEvent as Event
from .residents import get_or_create_employee_resident


class TurnoverFixture(watches.HousingWatchScenario):
    create_board = watches.HousingPreparationTests.create_board
    extension_upload = watches.HousingPreparationTests.extension_upload

    def seed(self):
        create = Stay.objects.create

        def legacy(**fields):
            if fields.get('assignment_type') == 'temporary':
                fields.update(assignment_type='temporary_unapproved', watch_period=None)
            return create(**fields)

        with patch.object(Stay.objects, 'create', side_effect=legacy):
            super().seed()

    def setUp(self):
        watches.HousingPreparationTests.setUp(self)
        self.board = board = self.create_board()
        board.arrival_from = self.today - timedelta(days=1)
        board.arrival_until = self.today
        self.code = self.beds[0].stable_id
        board.beds = {self.code: {'employee': self.person.pk, 'shift': 'day'},
                      self.beds[1].stable_id: {'employee': self.unnumbered.pk, 'shift': 'night'}}
        board.save()
        self.url = reverse('settlement_preparation_activate', args=[board.pk])
        self.preview = reverse('settlement_turnover', args=[board.pk])
        self.old = self.stay.resident.employee
        self.assertEqual(self.client.post(reverse('settlement_control_acquire')).status_code, 200)

    def review(self):
        response = self.client.get(self.preview, {'state': self.board.state})
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        return response.context['review']

    def choices(self, **selected):
        return dict(confirm='1', revision=self.board.revision, reviewed='yes',
                    action='turnover' if self.board.state == 'active' else '',
                    turnover_signature=self.review()['signature'], **selected)

    def submit(self, data):
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 302)
        self.board.refresh_from_db()
        self.stay.refresh_from_db()


class TurnoverTests(TurnoverFixture, TestCase):
    def test_preview_required_and_confirmed_departure_allows_planned_check_in(self):
        self.assertEqual(Client().get(self.preview, {'state': 'draft'}).status_code, 403)
        self.assertEqual(self.client.get(self.preview, {'state': 'active'}).status_code, 409)
        self.submit(dict(confirm='1', revision=self.board.revision))
        self.assertEqual(self.board.state, 'draft')
        review = self.review()
        self.assertEqual((review['departures'], len(review['rows'])), (1, 1))
        self.assertIn(self.old.full_name, review['rows'][0]['resident'])
        data = self.choices(left_stay=self.stay.pk)
        self.submit({**data, 'reviewed': ''})
        self.assertEqual(self.board.state, 'draft')
        self.assertIsNone(self.stay.terminated_at)
        self.submit(data)
        self.assertEqual(self.board.state, 'active')
        self.assertIsNotNone(self.stay.terminated_at)
        self.assertEqual(self.review()['rows'], [])
        self.submit(data)
        self.assertEqual(Stay.objects.count(), 3)
        self.assertEqual(Event.objects.filter(event_type=Event.EventType.TEMPORARY_RELEASED).count(), 1)
        self.assertEqual(Stay.objects.get(physical_bed=self.beds[0], terminated_at=None).resident.employee, self.person)

    def test_active_review_only_commits_selected_actions_and_never_replays(self):
        self.submit(self.choices())
        self.assertEqual(self.board.state, 'active')
        self.assertEqual(self.review()['departures'], 1)
        self.assertIsNone(self.stay.terminated_at)
        data = self.choices(left_stay=self.stay.pk)
        self.submit({**data, 'left_stay': [self.stay.pk, '10000000']})
        self.assertIsNone(self.stay.terminated_at)
        self.submit(data)
        self.assertIsNotNone(self.stay.terminated_at)
        self.assertEqual(self.review()['arrivals'], 1)
        self.assertFalse(Stay.objects.filter(resident__employee=self.person).exists())
        self.submit(data)
        self.assertEqual(self.review()['arrivals'], 1)
        arrived = self.choices(arrived_bed=self.code)
        self.submit(arrived)
        self.submit(arrived)
        self.assertEqual(Stay.objects.filter(resident__employee=self.person).count(), 1)
        self.assertEqual(self.review()['rows'], [])

    def test_previous_employee_without_replacement_also_reviewed(self):
        self.board.beds.pop(self.code)
        self.board.save()
        self.assertEqual(self.review()['departures'], 1)
        self.submit(self.choices())
        self.assertEqual(self.review()['departures'], 1)
        self.assertIsNone(self.stay.terminated_at)

    def test_new_official_extension_blocks_stale_or_forged_departure(self):
        stale = self.choices(left_stay=self.stay.pk)
        with patch('settlement.watch_turnover.approved_watch_extensions_on', return_value={self.old.pk: True}):
            self.assertEqual(self.review()['departures'], 0)
            for data in (stale, self.choices(left_stay=self.stay.pk)):
                self.submit(data)
                self.assertEqual(self.board.state, 'draft')
                self.assertIsNone(self.stay.terminated_at)

    def test_clerk_extension_protects_unmoved_resident(self):
        self.extension_upload(self.board, [[self.old.full_name, self.today + timedelta(days=5), 'согласован']])
        self.board.refresh_from_db()
        review = self.review()
        self.assertIn(self.old.pk, review['protected'])
        self.assertEqual(review['departures'], 0)
        self.submit(self.choices(left_stay=self.stay.pk))
        self.assertIsNone(self.stay.terminated_at)

    def test_planned_person_already_elsewhere_never_gets_a_second_bed(self):
        self.board.beds[self.beds[2].stable_id] = {'employee': self.old.pk, 'shift': 'day'}
        self.board.save()
        self.assertEqual(self.review()['departures'], 0)
        self.submit(self.choices())
        self.assertEqual(self.board.state, 'active')
        self.assertEqual(self.review()['arrivals'], 0)
        self.assertIn('уже числится', ' '.join(row['reason'] for row in self.review()['rows']))
        self.assertEqual(Stay.objects.filter(resident__employee=self.old).count(), 1)
        self.assertIsNone(self.stay.terminated_at)

    def next_board(self):
        self.submit(self.choices())
        previous = self.board
        self.url = reverse('settlement_preparation_create')
        watches.HousingPreparationTests._reuse_layout(self, previous)
        self.board = watches.HousingPreparation.objects.get(state='draft')
        self.board.beds = {self.beds[2].stable_id: {'employee': self.person.pk, 'shift': 'day'}}
        self.board.save()
        self.url = reverse('settlement_preparation_activate', args=[self.board.pk])
        self.preview = reverse('settlement_turnover', args=[self.board.pk])
        return f'{previous.pk}:{previous.revision}'

    def test_group_only_includes_exact_unchanged_automatic_stays(self):
        previous = self.next_board()
        review = self.review()
        self.assertEqual([r['name'].split(' · ')[0] for r in review['group']], [self.unnumbered.full_name])
        self.assertEqual(review['departures'], 1)
        self.submit(self.choices(departure_board=previous))
        self.assertEqual(self.board.state, 'active')
        self.assertIsNone(self.stay.terminated_at)
        self.assertIsNotNone(Stay.objects.get(resident__employee=self.unnumbered).terminated_at)

    def test_missed_group_departure_still_visible_for_individual_review(self):
        self.next_board()
        self.submit(self.choices())
        self.assertEqual(self.review()['departures'], 2)
        stay = Stay.objects.get(resident__employee=self.unnumbered)
        self.submit(self.choices(left_stay=stay.pk))
        stay.refresh_from_db()
        self.assertIsNotNone(stay.terminated_at)
        self.assertIsNone(self.stay.terminated_at)
        self.assertTrue(Event.objects.filter(payload__watch_action='departure', payload__occupancy_id=stay.pk).exists())

    def test_no_write_without_control_or_if_extensions_unavailable(self):
        valid = self.choices(left_stay=self.stay.pk)
        with patch('settlement.watch_turnover.preparation_extension_review', side_effect=OSError):
            self.assertEqual(self.client.get(self.preview, {'state': 'draft'}).status_code, 503)
            self.submit(valid)
            self.assertEqual(self.board.state, 'draft')
        second = Client()
        session = second.session
        session['employee_access_id'] = self.access.pk
        session.save()
        self.assertEqual(second.post(self.url, valid).status_code, 302)
        self.stay.refresh_from_db()
        self.assertIsNone(self.stay.terminated_at)

    def test_late_failure_rolls_back_departure_event_and_activation(self):
        from django.core.exceptions import ValidationError
        with patch('settlement.housing_preparation.check_in_watch', side_effect=ValidationError('Сбой')):
            self.submit(self.choices(left_stay=self.stay.pk))
        self.assertEqual(self.board.state, 'draft')
        self.assertIsNone(self.stay.terminated_at)
        self.assertFalse(Event.objects.filter(event_type=Event.EventType.TEMPORARY_RELEASED).exists())

    def test_both_dormitories_25_old_stays_three_planned_elsewhere(self):
        dorms = [self.beds[0].room.dormitory, watches.Dormitory.objects.create(number='6')]
        codes, residents = [], []
        for i in range(24):
            dorm = dorms[int(i >= 10)]
            number = 2 + i
            room = watches.PhysicalRoom.objects.create(
                dormitory=dorm, floor=2, number=number, capacity=6, transfer_status='transferred',
                corridor_side='left', side_position=number, sex_restriction='male_only',
            )
            code = f'KIS{dorm.number}-F2-R{number:02}-A1'
            bed = watches.PhysicalBed.objects.create(room=room, stable_id=code, block='A', position=1)
            old = self._employee(f'Прежний Тестовый {i}', sex='male', personnel_position=self.position)
            resident, _ = get_or_create_employee_resident(employee_id=old.pk)
            Stay.objects.create(resident=resident, physical_bed=bed, assignment_type='temporary_unapproved',
                                settled_by=self.access.employee, starts_at=self.before)
            codes.append(code)
            residents.append(old)
        for i, code in enumerate(codes):
            planned = residents[(i + 1) % 3] if i < 3 else self._employee(
                f'Заезд Тестовый {i}', sex='male', personnel_position=self.position,
            )
            self.board.beds[code] = {'employee': planned.pk, 'shift': 'day'}
        self.board.save()
        for phase in ('draft', 'active'):
            self.assertEqual(self.board.state, phase)
            review = self.review()
            self.assertEqual((len(review['rows']), review['departures']), (25, 22))
            self.assertEqual(sum(r['code'].startswith('KIS6') for r in review['rows']), 14)
            if phase == 'draft':
                self.submit(self.choices())
        self.submit(self.choices(left_stay=self.stay.pk))
        self.assertEqual(Stay.objects.filter(terminated_at__isnull=False).count(), 1)
        self.assertEqual(self.review()['arrivals'], 1)

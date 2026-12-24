from datetime import datetime
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from assignments.models import CrewPlan, CrewPlanSlot, CrewPlanStatus
from core.production_time import BUSINESS_TIME_ZONE
from references.models import Equipment, EquipmentType
from users.models import Role

from . import test_watch_turnover as base
from .models import EmployeeBedOccupancy as Stay, HousingPreparation, SettlementPlacementEvent as Event
from .residents import get_or_create_employee_resident
from .stay_dates import recorded_arrivals, handover_summary
from .turnover_rules import clock_presets
from .watch_turnover import turnover_review


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=BUSINESS_TIME_ZONE)


class ScheduledTurnoverTests(base.TurnoverFixture, TestCase):
    def setUp(self):
        self.enterContext(patch('django.utils.timezone.now', return_value=at(21, 12)))
        super().setUp()
        self.board.arrival_from = at(13, 14).date()
        self.board.arrival_until = at(14, 14).date()
        self.board.save()
        self.second = self.beds[1].stable_id
        self.stay.assignment_type = 'permanent'
        self.stay.starts_at = at(1, 10)
        self.stay.save(update_fields=['assignment_type', 'starts_at'])
        other = self._employee('Дневной Выезжающий Сотрудник', sex='male', personnel_position=self.position,
                               watch_composition=self.composition)
        resident, _ = get_or_create_employee_resident(employee_id=other.pk)
        self.day = Stay.objects.create(physical_bed=self.beds[1], resident=resident, assignment_type='permanent',
                                       settled_by=self.access.employee, starts_at=at(1, 10))
        self.old_board = HousingPreparation.objects.create(
            created_by=self.access, activated_by=self.access, activated_at=at(1, 10),
            outgoing_deputy=self.incoming_deputy, incoming_deputy=self.outgoing_deputy,
            outgoing_watch_seat='b', incoming_watch_seat='a', state='active',
            outgoing_deputy_name=self.incoming_deputy.full_name, incoming_deputy_name=self.outgoing_deputy.full_name,
            arrival_from=at(1, 10).date(), arrival_until=at(1, 10).date(),
            beds={s.physical_bed.stable_id: dict(employee=s.resident.employee_id, watch_stay=s.pk, watch_managed=True)
                  for s in (self.stay, self.day)})
        truck = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Перевахтовка'),
                                         garage_number='QA-13')
        role = Role.objects.create(code='qa-turnover', name='Проверка смены')
        for d, shift, employee in [(13, 'night', self.old), (14, 'day', other)]:
            plan = CrewPlan.objects.create(work_date=at(d, 12).date(), role=role, revision=1,
                                           status=CrewPlanStatus.PUBLISHED)
            CrewPlanSlot.objects.create(plan=plan, shift_type=shift, employee=employee, equipment=truck)
        self.times = dict(wave_release_night='18:00', wave_release_day='06:00',
                          wave_arrival_night='14:39', wave_arrival_day='14:15')

    def test_quick_clock_dates_are_scoped_to_the_active_watch(self):
        from types import SimpleNamespace
        following = SimpleNamespace(arrival_until=datetime(2027, 1, 14).date())
        presets = clock_presets(self.board, following)
        self.assertEqual(presets['dates'], ['2026-12-13', '2026-12-14'])
        self.assertEqual(presets['arrival'], '14:00')
        self.assertEqual(presets['planned'], '2027-01-14')
        self.assertEqual(presets['buses'], ['10:00', '22:00'])
        self.assertEqual(clock_presets(None, following)['dates'], [])
        self.assertEqual(clock_presets(None, following)['planned'], '')
        self.board.arrival_from = self.board.arrival_until
        self.assertEqual(clock_presets(self.board, None)['dates'], ['2026-12-14'])

    def test_bulk_confirmation_preserves_arrivals_buses_gap_and_previous_plan(self):
        review = self.review()
        self.assertEqual([w['key'] for w in review['waves']], ['night', 'day'])
        self.assertEqual(review['group'], [])
        self.assertEqual(review['count'], 2)
        data = self.choices(wave_bed=[self.code, self.second], **self.times)
        old_places = self.old_board.beds
        self.submit(data)
        self.assertEqual(self.board.state, 'active')
        self.day.refresh_from_db()
        self.assertEqual(self.day.terminated_at, at(14, 6))
        self.assertEqual(self.stay.terminated_at, at(13, 18))
        self.assertFalse(self.day.is_active_at(at(14, 9)))
        self.old_board.refresh_from_db()
        self.assertEqual(self.old_board.beds, old_places)
        night = Stay.objects.get(resident__employee=self.person)
        day = Stay.objects.get(resident__employee=self.unnumbered)
        self.assertEqual(night.starts_at, at(13, 18))
        self.assertEqual(day.starts_at, at(14, 14, 15))
        self.assertEqual(day.settled_at, self.board.activated_at)
        self.assertEqual(recorded_arrivals([day, night]), {night.pk: at(13, 14, 39), day.pk: at(14, 14, 15)})
        self.assertEqual(handover_summary(night)['bus'], '14.12.2026 10:00')
        self.assertEqual(handover_summary(day)['bus'], '14.12.2026 22:00')
        self.assertEqual(handover_summary(day)['departure'], '')
        self.submit(data)
        self.assertEqual(Stay.objects.count(), 4)
        self.assertFalse(self.review()['waves'])

    def test_partial_and_active_confirmation_only_change_checked_beds(self):
        self.submit(self.choices(wave_bed=self.code, **self.times))
        self.day.refresh_from_db()
        self.assertIsNone(self.day.terminated_at)
        self.assertEqual([w['key'] for w in self.review()['waves']], ['day'])
        self.submit(self.choices(wave_bed=self.second, **dict(self.times, wave_release_day='06:10')))
        self.day.refresh_from_db()
        self.assertEqual(self.day.terminated_at, at(14, 6, 10))
        self.assertEqual(Stay.objects.count(), 4)

    def test_release_without_arrival_does_not_check_in_from_plan(self):
        self.submit(self.choices(wave_bed=self.second, wave_only_day='yes', wave_release_day='06:00'))
        self.day.refresh_from_db()
        self.assertEqual(self.day.terminated_at, at(14, 6))
        self.assertFalse(Stay.objects.filter(resident__employee=self.unnumbered).exists())
        self.assertEqual(self.review()['arrivals'], 1)
        self.submit(self.choices(arrived_bed=self.second))
        self.assertEqual(Stay.objects.get(resident__employee=self.unnumbered).starts_at, at(21, 12))

    def test_unconfirmed_invalid_or_outdated_batch_cannot_release_beds(self):
        data = self.choices(wave_bed=[self.code, self.second], **self.times)
        for override in ({'reviewed': ''}, {'wave_bed': self.beds[2].stable_id},
                         {'wave_release_day': ''}, {'wave_bed': [self.code, self.code]},
                         {'wave_arrival_night': '25:01'}, {'wave_release_day': '23:01'}):
            self.submit(dict(data, **override))
            self.assertEqual(self.board.state, 'draft')
            self.assertIsNone(self.stay.terminated_at)
        with patch('settlement.watch_turnover.protected_employee_ids', return_value={self.old.pk}):
            self.assertEqual([w['key'] for w in self.review()['waves']], ['day'])
            self.submit(data)
        self.assertEqual(self.board.state, 'draft')
        with patch('settlement.watch_activation._check_in', side_effect=ValidationError('Сбой')):
            self.submit(data)
        self.assertIsNone(self.stay.terminated_at)
        self.assertEqual(self.board.state, 'draft')
        self.assertFalse(Event.objects.filter(payload__watch_action='bed_handover').exists())

    def test_unscheduled_and_future_shifts_are_not_assumed(self):
        with patch('settlement.turnover_shift.turnover_shifts', return_value={}):
            self.assertFalse(self.review()['waves'])
        review = turnover_review(self.board, at(13, 17, 59))
        self.assertFalse(any(w['ready'] for w in review['waves']))
        review = turnover_review(self.board, at(13, 18))
        self.assertEqual([w['ready'] for w in review['waves']], [True, False])

    def test_historical_pair_does_not_replace_recorded_departure_or_corrected_arrival(self):
        for stay, hour in ((self.stay, 10), (self.day, 22)):
            stay.terminated_at = at(14, hour)
            stay.save(update_fields=['terminated_at'])
        self.submit(self.choices())
        self.assertEqual(self.board.state, 'active')
        self.assertEqual(len(self.review()['waves']), 2)
        self.submit(self.choices(wave_bed=[self.code, self.second], **self.times))
        day = Stay.objects.get(resident__employee=self.unnumbered)
        self.assertEqual(handover_summary(day)['departure'], '14.12.2026 22:00')
        self.assertEqual(day.starts_at, at(14, 14, 15))
        self.assertFalse(self.review()['waves'])

    def test_day_card_keeps_the_gap_and_handles_a_later_arrival_correction(self):
        self.day.terminated_at = at(14, 22)
        self.day.save(update_fields=['terminated_at'])
        self.submit(self.choices())
        stay = Stay.objects.get(resident__employee=self.unnumbered)
        url = reverse('settlement_resident_detail', args=[stay.resident_id])

        def payload(arrival):
            card = self.client.get(url).json()['resident']
            return dict(revision=card['revision'], stay=dict(occupancy_id=stay.pk,
                        version=card['stay_edit']['version'], start=arrival, end=''))

        data = payload('2026-12-14T14:00')
        result = self.client.post(url, data, content_type='application/json')
        self.assertEqual(result.status_code, 409, result.content)
        conflict = result.json()['stay_conflict']
        self.assertEqual(conflict['offer']['release'], '2026-12-14T06:00')
        self.assertEqual(conflict['offer']['bus'], '2026-12-14T22:00')
        self.assertEqual(conflict['min'], '2026-12-14T06:00')
        data['stay']['handover'] = dict(token=conflict['token'], confirmed=True, at=conflict['min'])
        with patch('settlement.turnover_extensions.protected_employee_ids', return_value={self.day.resident.employee_id}):
            retry = self.client.post(url, data, content_type='application/json')
            self.assertEqual(retry.status_code, 409)
            self.assertNotIn('token', retry.json()['stay_conflict'])
        response = self.client.post(url, data, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.post(url, payload('2026-12-14T14:39'), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.day.refresh_from_db()
        stay.refresh_from_db()
        self.assertEqual(stay.starts_at, at(14, 14, 39))
        self.assertEqual(self.day.terminated_at, at(14, 6))
        self.assertEqual(handover_summary(stay)['departure'], '14.12.2026 22:00')

    def test_unknown_shift_requires_a_manual_clock_but_allows_a_confirmed_morning_gap(self):
        CrewPlanSlot.objects.filter(employee_id=self.day.resident.employee_id).delete()
        self.day.terminated_at = at(14, 22)
        self.day.save(update_fields=['terminated_at'])
        self.submit(self.choices())
        stay = Stay.objects.get(resident__employee=self.unnumbered)
        url = reverse('settlement_resident_detail', args=[stay.resident_id])
        card = self.client.get(url).json()['resident']
        data = dict(revision=card['revision'], stay=dict(occupancy_id=stay.pk, version=card['stay_edit']['version'],
                                                        start='2026-12-14T14:07', end=''))
        response = self.client.post(url, data, content_type='application/json')
        self.assertEqual(response.status_code, 409, response.content)
        conflict = response.json()['stay_conflict']
        self.assertFalse(conflict['offer'])
        self.assertEqual(conflict['choices'], ['2026-12-14T06:00'])
        self.assertEqual(conflict['min'], '2026-12-14T06:00')
        data['stay']['handover'] = dict(token=conflict['token'], confirmed=True, at='2026-12-14T06:08')
        self.assertEqual(self.client.post(url, data, content_type='application/json').status_code, 200)
        stay.refresh_from_db()
        self.day.refresh_from_db()
        self.assertEqual(stay.starts_at, at(14, 14, 7))
        self.assertEqual(self.day.terminated_at, at(14, 6, 8))
        self.assertEqual(handover_summary(stay)['bus'], '')

    def test_night_card_uses_outgoing_shift_and_rechecks_it_at_save(self):
        self.stay.terminated_at = at(14, 10)
        self.stay.save(update_fields=['terminated_at'])
        self.submit(self.choices())
        stay = Stay.objects.get(resident__employee=self.person)
        url = reverse('settlement_resident_detail', args=[stay.resident_id])
        card = self.client.get(url).json()['resident']
        data = dict(revision=card['revision'], stay=dict(occupancy_id=stay.pk, version=card['stay_edit']['version'],
                                                        start='2026-12-13T14:39', end=''))
        response = self.client.post(url, data, content_type='application/json')
        self.assertEqual(response.status_code, 409, response.content)
        conflict = response.json()['stay_conflict']
        self.assertEqual(conflict['offer']['release'], '2026-12-13T18:00')
        self.assertEqual(conflict['choices'], ['2026-12-13T18:00'])
        data['stay']['handover'] = dict(token=conflict['token'], confirmed=True, at=conflict['offer']['release'])
        with patch('settlement.turnover_shift.turnover_shifts', return_value={}):
            self.assertEqual(self.client.post(url, data, content_type='application/json').status_code, 409)
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.terminated_at, at(14, 10))
        self.assertEqual(self.client.post(url, data, content_type='application/json').status_code, 200)
        stay.refresh_from_db()
        self.assertEqual(stay.starts_at, at(13, 18))
        self.assertEqual(recorded_arrivals([stay])[stay.pk], at(13, 14, 39))
        self.assertEqual(handover_summary(stay)['departure'], '14.12.2026 10:00')

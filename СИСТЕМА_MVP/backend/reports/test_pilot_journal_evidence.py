from datetime import datetime, timedelta

from django.test import TestCase

from assignments.models import HaulAssignment
from assignments.tablet_usage import TABLET_FOREGROUND, TABLET_INTERACTION
from core.production_time import BUSINESS_TIME_ZONE
from references.models import Equipment, EquipmentType
from shifts.models import EmployeeShift
from trips.models import DispatcherActionLog, DispatcherActionType, DispatcherDutyTracking, DispatcherDutyWindow
from users.models import Employee, EmployeeAccess, Role

from .pilot_journal_data import journal_days, public_days


class PilotJournalEvidenceTests(TestCase):
    morning = datetime(2026, 12, 9, 7, tzinfo=BUSINESS_TIME_ZONE)

    def setUp(self):
        self.employee = Employee.objects.create(full_name='Сотрудник для проверки', status=Employee.Status.ACTIVE)

    def shift(self, role, start, stop, *, kind='day'):
        return EmployeeShift.objects.create(employee=self.employee, workplace_code=role,
                                            shift_type=kind, opened_at=start, closed_at=stop)

    def observed(self, shift, kind, at, digest='first'):
        DispatcherDutyWindow.objects.create(shift=shift, window_id=kind, session_digest=digest,
                                            state='visible', started_at=at, last_seen_at=at, last_sequence=1)

    def slots(self, now):
        return journal_days(self.morning.date(), self.morning.date(), now=now)[0]['slots']

    def test_tablet_deduplicates_interactions_and_keeps_early_takeover_with_its_night_shift(self):
        evening = self.morning + timedelta(hours=12)
        early = evening - timedelta(minutes=10)
        shift = self.shift('mining_master', early, evening + timedelta(hours=12), kind='night')
        self.observed(shift, TABLET_INTERACTION, early)
        self.observed(shift, TABLET_INTERACTION, early + timedelta(seconds=40), digest='second')
        self.observed(shift, TABLET_INTERACTION, evening + timedelta(hours=8))
        self.observed(shift, TABLET_INTERACTION, early - timedelta(minutes=1))
        self.observed(shift, TABLET_INTERACTION, shift.closed_at)
        day, night = self.slots(shift.closed_at)
        self.assertEqual(day['master_evidence']['code'], 'unknown')
        self.assertEqual(night['master_evidence']['brief'], '2 мин с действиями')
        self.assertIn('Минут с действиями на планшете: 2.', night['master'][0]['text'])

    def test_visible_tablet_without_interactions_counts_only_as_opening(self):
        shift = self.shift('mining_master', self.morning, self.morning + timedelta(hours=12))
        self.observed(shift, TABLET_FOREGROUND, self.morning + timedelta(minutes=1))
        self.observed(shift, TABLET_INTERACTION, self.morning + timedelta(hours=2))
        day, night = self.slots(self.morning + timedelta(hours=1))
        self.assertEqual(day['master_evidence']['code'], 'opening')
        self.assertIn('Получен сигнал экрана', day['master'][0]['text'])
        self.assertEqual(day['phase'], 'live')
        self.assertEqual(night['phase'], 'future')
        self.assertEqual(night['master_evidence']['code'], 'future')

    def test_legacy_shift_requires_unambiguous_master_role(self):
        self.shift('', self.morning, self.morning + timedelta(hours=12))
        for code, expected in [('mining_master', 'opening'), ('dispatcher', 'unknown')]:
            role, _ = Role.objects.get_or_create(code=code, defaults={'name': code})
            EmployeeAccess.objects.create(employee=self.employee, role=role, access_code='333333',
                                          status=EmployeeAccess.Status.ACTIVATED)
            day, _ = self.slots(self.morning + timedelta(hours=2))
            self.assertEqual(day['master_evidence']['code'], expected)

    def test_dispatcher_without_shift_differentiates_incomplete_coverage_from_missing_opening(self):
        DispatcherDutyTracking.objects.update_or_create(pk=1, defaults={'started_at': self.morning +
                                                                        timedelta(minutes=1)})
        day, night = self.slots(self.morning + timedelta(days=1))
        self.assertEqual(day['dispatcher_evidence']['code'], 'unknown')
        self.assertEqual(night['dispatcher_evidence']['code'], 'missing')
        self.assertEqual(night['phase'], 'finished')

    def test_dispatcher_last_operation_shown_without_private_event_details(self):
        DispatcherDutyTracking.objects.update_or_create(pk=1, defaults={'started_at': self.morning})
        shift = self.shift('dispatcher', self.morning, self.morning + timedelta(hours=12))
        for offset, kind in [(10, DispatcherActionType.CANCEL_TRIP), (25, 'Внутреннее имя')]:
            log = DispatcherActionLog.objects.create(
                actor=self.employee, actor_role_code='dispatcher', duty_shift=shift,
                action_type=kind, target_summary='Внутренняя причина',
            )
            DispatcherActionLog.objects.filter(pk=log.pk).update(created_at=self.morning + timedelta(minutes=offset))
        days = journal_days(self.morning.date(), self.morning.date(), now=self.morning + timedelta(hours=12))
        slot = days[0]['slots'][0]
        self.assertEqual(slot['dispatcher_evidence']['brief'], 'Операций — 2')
        self.assertIn('07:25 — Операция в пульте', slot['dispatcher'][0]['text'])
        guest = str(public_days(days))
        self.assertNotIn('Внутренн', guest)
        self.assertNotIn(self.employee.full_name, guest)

    def test_master_assignment_requires_unambiguous_active_shift_even_across_selected_dates(self):
        early = self.morning - timedelta(days=1)
        self.shift('mining_master', early, self.morning + timedelta(hours=1))
        self.shift('mining_master', self.morning, self.morning + timedelta(hours=12))
        equipment_type, _ = EquipmentType.objects.get_or_create(name='Техника испытаний')
        excavator, truck = [Equipment.objects.create(equipment_type=equipment_type, garage_number=str(n))
                            for n in (1, 2)]
        assignment = HaulAssignment.objects.create(excavator=excavator, truck=truck, assigned_by=self.employee)
        HaulAssignment.objects.filter(pk=assignment.pk).update(assigned_at=self.morning + timedelta(minutes=5))
        day, _ = self.slots(self.morning + timedelta(hours=8))
        self.assertEqual(day['master_evidence']['code'], 'opening')
        HaulAssignment.objects.filter(pk=assignment.pk).update(assigned_at=self.morning + timedelta(hours=2))
        day, _ = self.slots(self.morning + timedelta(hours=8))
        self.assertEqual(day['master_evidence']['brief'], 'Изменений назначений — 1')
        role, _ = Role.objects.get_or_create(code='manager', defaults={'name': 'Руководитель'})
        EmployeeAccess.objects.create(employee=self.employee, role=role, access_code='333333',
                                      status=EmployeeAccess.Status.ACTIVATED)
        day, _ = self.slots(self.morning + timedelta(hours=8))
        self.assertEqual(day['master_evidence']['code'], 'opening')

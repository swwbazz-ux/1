from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from assignments.models import ExcavatorPlacement, HaulAssignment
from assignments.tablet_usage import TABLET_FOREGROUND, TABLET_INTERACTION
from core.production_time import BUSINESS_TIME_ZONE
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from shifts.models import EmployeeShift
from trips.models import DispatcherActionLog, DispatcherActionType, DispatcherDutyTracking, DispatcherDutyWindow
from users.live_monitor import OBSERVER_MODE_CONTROL, create_observer_token
from users.models import Employee, EmployeeAccess, Role

from .pilot_journal import period_summary
from .pilot_journal_data import PILOT_RESPONSIBLE_NAME, journal_days, pilot_responsible_employee_id, public_days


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

    def test_intervention_summary_counts_each_actor_and_does_not_guess_missing_workplace(self):
        other = Employee.objects.create(full_name=PILOT_RESPONSIBLE_NAME)
        for actor, detail in ((other, 'Пульт горного мастера · Гараж'), (self.employee, 'Пульт не записан')):
            row = DispatcherActionLog.objects.create(
                actor=actor, actor_role_code='admin', action_type=DispatcherActionType.CANCEL_ASSIGNMENT,
                target_summary='Самосвал № 45', duty_detail=detail, reason='Пульт горного диспетчера',
            )
            DispatcherActionLog.objects.filter(pk=row.pk).update(created_at=self.morning)
        day, night = self.slots(self.morning + timedelta(hours=1))
        brief = day['intervention_brief']
        self.assertEqual(brief['actor'], 'Исполнителей — 2')
        self.assertEqual(brief['times'], '07:00')
        self.assertEqual(brief['sources'], 'Пульт мастера — 1 · Пульт не указан — 1')
        self.assertEqual(len(day['interventions']), 2)
        self.assertIsNone(night['intervention_brief'])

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
        self.assertFalse(day['master'][0]['active'])
        self.assertEqual(day['master_evidence']['label'], 'Смену открыли, действий не зафиксировано')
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

    def test_finished_shift_opened_without_actions_is_neither_missing_nor_active(self):
        self.shift('mining_master', self.morning, self.morning + timedelta(hours=12))
        self.shift('dispatcher', self.morning, self.morning + timedelta(hours=12))
        days = journal_days(self.morning.date(), self.morning.date(), now=self.morning + timedelta(hours=13))
        summary = period_summary(days)
        self.assertEqual(summary['finished'], 1)
        for role in ('master', 'dispatcher'):
            self.assertEqual(summary[role], 0)
            self.assertEqual(summary[f'{role}_unrecorded'], 0)
            self.assertEqual(summary[f'{role}_opening'], 1)
            self.assertFalse(days[0]['slots'][0][role][0]['active'])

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
        control_log = DispatcherActionLog.objects.create(
            actor=self.employee, actor_role_code='observer', haul_assignment=assignment,
            action_type=DispatcherActionType.CANCEL_ASSIGNMENT, target_summary='Старая операция управления',
        )
        day, _ = self.slots(self.morning + timedelta(hours=8))
        self.assertEqual(day['master_evidence']['code'], 'opening')
        self.assertFalse(day['interventions'])
        control_log.delete()
        role, _ = Role.objects.get_or_create(code='manager', defaults={'name': 'Руководитель'})
        EmployeeAccess.objects.create(employee=self.employee, role=role, access_code='333333',
                                      status=EmployeeAccess.Status.ACTIVATED)
        day, _ = self.slots(self.morning + timedelta(hours=8))
        self.assertEqual(day['master_evidence']['code'], 'opening')


class PilotInterventionCommandTests(TestCase):
    morning = datetime(2026, 12, 9, 7, tzinfo=BUSINESS_TIME_ZONE)

    @classmethod
    def setUpTestData(cls):
        for code, name in [('admin', 'Администратор проверки'),
                           ('dispatcher', 'Диспетчер проверки'), ('mining_master', 'Мастер проверки')]:
            role, _ = Role.objects.get_or_create(code=code, defaults={'name': code})
            employee = Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE)
            access = EmployeeAccess.objects.create(employee=employee, role=role, access_code='123456',
                                                   status=EmployeeAccess.Status.ACTIVATED)
            setattr(cls, code, access)
            if code != 'admin':
                EmployeeShift.objects.create(employee=employee, workplace_code=code, shift_type='day',
                                             opened_at=cls.morning)
        truck_kind, _ = EquipmentType.objects.get_or_create(name='Самосвал')
        excavator_kind, _ = EquipmentType.objects.get_or_create(name='Экскаватор')
        cls.truck = Equipment.objects.create(equipment_type=truck_kind, garage_number='71')
        cls.excavator = Equipment.objects.create(equipment_type=excavator_kind, garage_number='72')
        ExcavatorPlacement.objects.create(
            excavator=cls.excavator, zone=ExcavatorPlacement.Zone.ACTIVE,
            loading_horizon='135', loading_block='1',
            work_rock_type=RockType.objects.create(name='Руда испытаний'),
            work_dump_point=DumpPoint.objects.create(name='Пункт испытаний'),
        )

    def assign(self, route, access, *, control=False):
        url = reverse(route)
        kwargs = {}
        if control:
            kwargs['HTTP_X_OBSERVER_TOKEN'] = create_observer_token(
                actor_access=self.admin, target_access=access, mode=OBSERVER_MODE_CONTROL,
            )
        else:
            session = self.client.session
            session['employee_access_id'] = access.pk
            session.save()
        payload = {'action': 'assign', 'client_action_id': 'pilot-audit-1', 'truck_id': self.truck.pk,
                   'excavator_id': self.excavator.pk, 'expected_assignment_state_id': 0}
        now = self.morning + timedelta(minutes=45)
        with patch('django.utils.timezone.now', return_value=now):
            response = self.client.post(url, payload, content_type='application/json', **kwargs)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(response.json()['created'])
            retry = self.client.post(url, payload, content_type='application/json', **kwargs)
            self.assertEqual(retry.json()['assignment_id'], response.json()['assignment_id'])
        return journal_days(self.morning.date(), self.morning.date(), now=now)[0]['slots'][0]

    def assert_intervention(self, slot, source):
        row = DispatcherActionLog.objects.get()
        self.assertEqual((row.actor_id, row.actor_role_code, row.duty_shift_id), (self.admin.employee_id, 'admin', None))
        self.assertEqual(HaulAssignment.objects.get().assigned_by_id, self.admin.employee_id)
        self.assertEqual(len(slot['interventions']), 1)
        for value in ('07:45', self.admin.employee.full_name, source, self.truck.garage_number):
            self.assertIn(value, slot['interventions'][0])
        self.assertEqual(slot['intervention_brief']['times'], '07:45')
        self.assertEqual(slot['intervention_brief']['sources'], source.replace('горного ', ''))
        if source == 'Пульт горного диспетчера':
            self.assertIn('Ожидает подтверждения', row.duty_detail)
            self.assertEqual(slot['intervention_brief']['title'], f'{row.target_summary}. Ожидает подтверждения')
        else:
            self.assertEqual(slot['intervention_brief']['title'], row.target_summary)
        self.assertEqual(slot['dispatcher_evidence']['code'], 'opening')
        self.assertEqual(slot['master_evidence']['code'], 'opening')

    def test_admin_assigning_from_own_dispatcher_access(self):
        self.assert_intervention(self.assign('dispatcher_assign_truck', self.admin), 'Пульт горного диспетчера')

    def test_admin_assigning_in_signed_dispatcher_control(self):
        self.assert_intervention(self.assign('dispatcher_assign_truck', self.dispatcher, control=True),
                                 'Пульт горного диспетчера')

    def test_admin_assigning_in_signed_master_control(self):
        self.assert_intervention(self.assign('mining_master_assign_truck', self.mining_master, control=True),
                                 'Пульт горного мастера')

    def test_dispatcher_assignment_remains_in_own_shift(self):
        slot = self.assign('dispatcher_assign_truck', self.dispatcher)
        self.assertEqual(slot['dispatcher_evidence']['brief'], 'Операций — 1')
        self.assertFalse(slot['interventions'])

    def test_master_assignment_remains_in_own_shift(self):
        slot = self.assign('mining_master_assign_truck', self.mining_master)
        self.assertEqual(slot['master_evidence']['brief'], 'Изменений назначений — 1')
        self.assertFalse(slot['interventions'])

    def test_responsible_logged_in_as_dispatcher_is_not_counted_as_staff(self):
        dispatcher = self.dispatcher.employee
        Employee.objects.filter(pk=dispatcher.pk).update(full_name=PILOT_RESPONSIBLE_NAME)
        slot = self.assign('dispatcher_assign_truck', self.dispatcher)
        operation = DispatcherActionLog.objects.get()
        self.assertEqual(operation.actor_role_code, 'dispatcher')
        self.assertEqual(operation.actor_id, dispatcher.pk)
        self.assertTrue(operation.duty_shift_id)
        self.assertEqual(slot['dispatcher_evidence']['code'], 'unknown')
        self.assertNotIn(PILOT_RESPONSIBLE_NAME, str(slot['dispatcher']))
        self.assertEqual(len(slot['interventions']), 1)
        self.assertIn(PILOT_RESPONSIBLE_NAME, slot['interventions'][0])
        self.assertIn('Пульт горного диспетчера', slot['interventions'][0])
        self.assertEqual(slot['intervention_brief']['actor'], 'Сергеев В. В.')
        self.assertEqual(slot['intervention_brief']['sources'], 'Пульт диспетчера')

        day = self.morning.date()
        finished = self.morning + timedelta(hours=12)
        internal = journal_days(day, day, now=finished)
        guest_data = journal_days(day, day, now=finished, include_interventions=False)
        self.assertEqual(period_summary(internal)['dispatcher'], 0)
        self.assertEqual(guest_data[0]['slots'][0]['dispatcher_evidence']['code'], 'unknown')
        self.assertNotIn(PILOT_RESPONSIBLE_NAME, str(public_days(internal)))
        live = journal_days(day, day, now=finished, published_only=True)
        self.assertEqual(period_summary(live)['dispatcher_unrecorded'], 1)
        self.assertEqual(live[0]['slots'][0]['interventions'], slot['interventions'])
        self.assertFalse(live[0]['slots'][0]['dispatcher'])

        replacement = Employee.objects.create(full_name='Другой диспетчер')
        shift = EmployeeShift.objects.create(employee=replacement, workplace_code='dispatcher', shift_type='day',
                                             opened_at=self.morning)
        action = DispatcherActionLog.objects.create(
            actor=replacement, actor_role_code='dispatcher', duty_shift=shift,
            action_type=DispatcherActionType.CANCEL_ASSIGNMENT, target_summary='Операция диспетчера смены',
        )
        DispatcherActionLog.objects.filter(pk=action.pk).update(created_at=self.morning+timedelta(hours=1))
        days = journal_days(day, day, now=finished)
        self.assertEqual(days[0]['slots'][0]['dispatcher_evidence']['brief'], 'Операций — 1')
        self.assertEqual(period_summary(days)['dispatcher'], 1)
        self.assertEqual(len(days[0]['slots'][0]['interventions']), 1)

    def test_responsible_logged_in_as_master_moves_assignment_to_interventions(self):
        Employee.objects.filter(pk=self.mining_master.employee_id).update(full_name=PILOT_RESPONSIBLE_NAME)
        slot = self.assign('mining_master_assign_truck', self.mining_master)
        self.assertEqual(slot['master_evidence']['code'], 'unknown')
        self.assertEqual(len(slot['interventions']), 1)
        self.assertIn('Пульт горного мастера', slot['interventions'][0])
        self.assertIn(PILOT_RESPONSIBLE_NAME, slot['interventions'][0])

        now = self.morning + timedelta(hours=1)
        operation = DispatcherActionLog.objects.create(
            actor=self.mining_master.employee, actor_role_code='mining_master', haul_assignment=HaulAssignment.objects.get(),
            action_type=DispatcherActionType.CANCEL_ASSIGNMENT, target_summary='Подтверждена смена расстановки',
        )
        DispatcherActionLog.objects.filter(pk=operation.pk).update(created_at=now)
        slots = journal_days(self.morning.date(), self.morning.date(), now=now)[0]['slots']
        self.assertEqual(len(slots[0]['interventions']), 1)
        self.assertIn('Подтверждена смена расстановки', slots[0]['interventions'][0])

    def test_responsible_identifies_unique_admin_among_namesakes(self):
        for employee_id in (self.admin.employee_id, self.dispatcher.employee_id):
            Employee.objects.filter(pk=employee_id).update(full_name=PILOT_RESPONSIBLE_NAME)
        self.assertEqual(pilot_responsible_employee_id(), self.admin.employee_id)

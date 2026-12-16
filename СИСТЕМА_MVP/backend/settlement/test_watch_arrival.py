from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from assignments.models import CrewPlan, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment
from assignments.services import get_active_equipment_assignment, get_or_create_crew_draft, publish_crew_plan
from assignments.test_deputy_arrival_roster_routing import DeputyArrivalRosterRoutingQueueTests as RoutingFixture
from core.production_time import production_day_bounds, production_shift_bounds, production_work_date
from references.models import Dormitory, Equipment, EquipmentType
from rotations.models import ArrivalRosterRoutingEvent, ArrivalRosterRoutingRow, ArrivalRosterVersion
from rotations.employee_watch_profile_changes import apply_employee_watch_profile_change, create_employee_watch_profile_change_draft
from shifts.brigade_phase_calendar import create_watch_period_brigade_phase_draft, confirm_watch_period_brigade_phase_version
from rotations.timekeeper_auth import start_timekeeper_app_session
from shifts.models import WatchPeriod
from users.models import DeputySeat, Employee, EmployeeAccess, PersonnelPosition, WorkSchedule

from .models import EmployeeBedOccupancy, PhysicalBed, PhysicalRoom, SettlementResident, SettlementBedReserve, WatchArrivalApproval, WatchArrivalDraft
from .test_arrival_roster_cohort_readiness import ArrivalRosterCohortReadinessTests as CalendarFixture
from .watch_arrival_scope import deputy_can_access_draft, deputy_watch_records
from .watch_arrival import archives, capture_archive, housing_suggestions, prepare_draft, validate_employee_schedule_correction
from .watch_arrival_transfer import project_checkin_url


class WatchArrivalTests(TestCase):
    _employee = RoutingFixture._employee
    _insert = RoutingFixture._insert
    _confirmed_batch = RoutingFixture._confirmed_batch
    _routing_row = RoutingFixture._routing_row
    _confirm_calendar = CalendarFixture._confirm_calendar

    def setUp(self):
        RoutingFixture.setUp(self)
        self.schedule = WorkSchedule.objects.get(code='schedule_12')
        self.position.settlement_category = PersonnelPosition.SettlementCategory.WORKER
        self.position.save(update_fields=['settlement_category'])
        today = production_work_date()
        self.source = WatchPeriod.objects.create(
            name='Снимок бригады', watch_composition=self.composition,
            starts_on=today - timedelta(days=14), ends_on=today + timedelta(days=1), is_active=True,
        )
        self.target = WatchPeriod.objects.create(
            name='Целевой заезд', watch_composition=self.composition,
            starts_on=today + timedelta(days=17), ends_on=today + timedelta(days=30), is_active=True,
        )
        self.period = self.source
        self._confirm_calendar()
        self.period = self.target
        self._confirm_calendar(phases=[
            {'brigade_number': 1, 'phase': 'day'}, {'brigade_number': 2, 'phase': 'night'},
            {'brigade_number': 3, 'phase': 'off'}, {'brigade_number': 4, 'phase': 'off'},
        ], order_number='Целевая вахта № 2')
        self.source_version, self.source_batch = self._confirmed_batch(self.source)
        self.target_version, self.target_batch = self._confirmed_batch(self.target)
        self.clerk = self._employee('Проверочный делопроизводитель')
        self.clerk_access = EmployeeAccess.objects.create(employee=self.clerk, role=self.clerk_role, access_code='archive-clerk',
                                                        status=EmployeeAccess.Status.ACTIVATED, is_active=True)
        self.returning, self.departed, self.late, self.newcomer = [
            self._employee(name, work_schedule=self.schedule, brigade_number=2,
                           watch_composition=self.composition, personnel_position=self.position,
                           base_specialization=self.driver_specialization, sex=Employee.Sex.MALE)
            for name in ('Возвращается Тестовый', 'Уволен Тестовый', 'Опоздает Тестовый', 'Новичок Тестовый')
        ]
        dorm = Dormitory.objects.create(number='5')
        room = PhysicalRoom.objects.create(dormitory=dorm, floor=1, number=1, capacity=6,
                                           transfer_status='transferred', sex_restriction='male_only',
                                           corridor_side='left', side_position=1)
        self.beds = [PhysicalBed.objects.create(room=room, stable_id=f'KIS5-F1-R1-A{i}', block='A', position=i) for i in range(1, 4)]
        type_, _ = EquipmentType.objects.get_or_create(name='Самосвал')
        self.trucks = [Equipment.objects.create(equipment_type=type_, garage_number=f'ARCH-{i}') for i in range(3)]
        plan = CrewPlan.objects.create(role=self.driver_role, status=CrewPlanStatus.PUBLISHED, work_date=today)
        for employee, bed, truck in zip((self.returning, self.departed, self.late), self.beds, self.trucks, strict=True):
            route = self.add_row(employee, self.source_batch)
            start, _ = production_day_bounds(self.source.starts_on)
            _, end = production_day_bounds(self.source.ends_on)
            EmployeeBedOccupancy.objects.create(
                resident=route.resident, physical_bed=bed, assignment_type='permanent',
                starts_at=start, ends_at=end, settled_by=self.clerk, work_shift='day',
                shift_source_kind='clerk_selected', shift_source_fingerprint='archive-fixture',
                shift_selected_at=timezone.now(), shift_selected_by_access=self.clerk_access,
                shift_selection_basis='Проверочные данные',
            )
            CrewPlanSlot.objects.create(plan=plan, equipment=truck, employee=employee, shift_type='day')
        self.add_row(self.returning, self.target_batch)
        self.add_row(self.newcomer, self.target_batch)
        self.add_row(self.late, self.target_batch, arrival=self.target.starts_on + timedelta(days=2))

    def add_row(self, employee, batch, *, arrival=None, participation='arriving'):
        insert = self._insert

        def insert_or_reuse(obj):
            if isinstance(obj, SettlementResident):
                existing = SettlementResident.objects.filter(employee=employee).first()
                if existing:
                    return existing
            return insert(obj)

        with patch.object(self, '_insert', side_effect=insert_or_reuse):
            row = self._routing_row(employee=employee, batch=batch, participation=participation)
        ArrivalRosterRoutingRow._base_manager.filter(pk=row.pk).update(dates_snapshot={
            'arrival_on': (arrival or batch.watch_period.starts_on).isoformat(),
            'departure_on': batch.watch_period.ends_on.isoformat(),
        })
        return row

    def capture(self):
        return capture_archive(period=self.source, schedule_id=self.schedule.pk, brigade=2, access=self.clerk_access,
                               temporary_slots=set())

    def prepare(self, **kwargs):
        return prepare_draft(target_id=self.target.pk, schedule_id=self.schedule.pk, brigade=2, **kwargs)

    def dismiss(self):
        Employee.objects.filter(pk=self.departed.pk).update(status=Employee.Status.DISMISSED, is_active=False)

    def replace_roster(self):
        old = ArrivalRosterVersion.objects.get(watch_period=self.target, status=ArrivalRosterVersion.Status.CONFIRMED)
        ArrivalRosterVersion._base_manager.filter(pk=old.pk).update(
            status=ArrivalRosterVersion.Status.SUPERSEDED, superseded_at=timezone.now(),
        )
        return self._confirmed_batch(self.target)[1]

    def login(self, access, *, timekeeper=False):
        client = Client()
        session = client.session
        if timekeeper:
            request = RequestFactory().get('/')
            request.session = session
            start_timekeeper_app_session(request, access, device_kind='desktop')
        else:
            session['employee_access_id'] = access.pk
        session.save()
        client.cookies['sessionid'] = session.session_key
        return client

    def test_transition_uses_official_target_brigade_and_keeps_old_housing_and_placement(self):
        old, _ = WorkSchedule.objects.get_or_create(code='schedule_12_1_2026', defaults={'name': 'График 12/1 2026', 'brigade_count': 4})
        for period, schedule, designation, phases in (
            (self.source, old, 'График №12/1', ('day', 'night', 'off', 'off')),
            (self.target, self.schedule, 'График №12', ('off', 'off', 'night', 'day')),
        ):
            version = create_watch_period_brigade_phase_draft(
                watch_period_id=period.pk, work_schedule_id=schedule.pk, actor_access_id=self.timekeeper_access.pk,
                order_number='Cмена графика', order_date=self.source.starts_on, effective_from=period.starts_on,
                order_document_sha256='a' * 64, schedule_document_sha256='b' * 64, schedule_designation=designation,
                brigade_phases=[{'brigade_number': i, 'phase': value} for i, value in enumerate(phases, 1)],
            )
            confirm_watch_period_brigade_phase_version(version_id=version.pk, actor_access_id=self.timekeeper_access.pk)
        person = self._employee('Проверочный переход', work_schedule=old, brigade_number=1,
                                watch_composition=self.composition, personnel_position=self.position,
                                base_specialization=self.driver_specialization, sex=Employee.Sex.MALE)
        member = self.add_row(person, self.source_batch)
        self.add_row(person, self.target_batch)
        truck = Equipment.objects.create(equipment_type=self.trucks[0].equipment_type, garage_number='OLD-12')
        published = CrewPlanSlot.objects.create(plan=CrewPlan.objects.get(), equipment=truck, employee=person, shift_type='day')
        bed = PhysicalBed.objects.create(room=self.beds[0].room, stable_id='KIS5-F1-R1-B1', block='B', position=1)
        stay = EmployeeBedOccupancy.objects.create(
            resident=member.resident, physical_bed=bed, assignment_type='permanent', settled_by=self.clerk,
            starts_at=production_day_bounds(self.source.starts_on)[0], ends_at=production_day_bounds(self.source.ends_on)[1],
        )
        archived = capture_archive(period=self.source, schedule_id=old.pk, brigade=1, access=self.clerk_access, temporary_slots=set())
        with self.assertRaisesMessage(ValidationError, 'Исходный профиль использован'):
            validate_employee_schedule_correction(person, self.schedule, 3)
        change = create_employee_watch_profile_change_draft(
            employee_id=person.pk, effective_watch_period_id=self.target.pk, new_work_schedule_id=self.schedule.pk,
            new_brigade_number=3, new_watch_composition_id=self.composition.pk, basis_kind='employee_application',
            basis_number='12', basis_date=self.source.starts_on, basis='Подтверждённое назначение',
            actor_access_id=self.timekeeper_access.pk,
        )
        apply_employee_watch_profile_change(change_id=change.pk, actor_access_id=self.timekeeper_access.pk)
        with self.assertRaisesMessage(ValidationError, 'Нет подтверждённого архива'):
            prepare_draft(target_id=self.target.pk, schedule_id=self.schedule.pk, brigade=4)
        project = prepare_draft(target_id=self.target.pk, schedule_id=self.schedule.pk, brigade=3)
        self.assertEqual(project.source_id, archived.pk)
        for scope, visible in ((('1', '2'), True), (('3', '4'), False)):
            self.assertEqual(deputy_watch_records(archives(), scope, archived=True).filter(pk=archived.pk).exists(), visible)
            self.assertEqual(deputy_can_access_draft(project, scope), visible)
        row = project.rows[str(person.pk)]
        self.assertEqual((row['equipment'], row['work_shift'], row['bed']), (truck.pk, 'night', bed.stable_id))
        approved = prepare_draft(target_id=self.target.pk, schedule_id=self.schedule.pk, brigade=3,
                                 draft_id=project.pk, revision=project.revision, actor=self.deputy_access, approve=True)
        self.assertEqual(approved.approvals.get().rows, approved.rows)
        self.assertTrue(housing_suggestions(approved))
        stay.refresh_from_db()
        published.refresh_from_db()
        person.refresh_from_db()
        self.assertEqual((stay.physical_bed_id, stay.terminated_at, published.shift_type), (bed.pk, None, 'day'))
        self.assertEqual((person.work_schedule_id, person.brigade_number), (old.pk, 1))

        # A second authentic archive for the target key must never silently replace the approved source.
        self.period = self.source
        self._confirm_calendar(phases=[
            {'brigade_number': 1, 'phase': 'off'}, {'brigade_number': 2, 'phase': 'off'},
            {'brigade_number': 3, 'phase': 'day'}, {'brigade_number': 4, 'phase': 'night'},
        ], order_number='Второй архив бригады')
        native = self._employee('Проверочный прежний состав', work_schedule=self.schedule, brigade_number=3,
                                watch_composition=self.composition, personnel_position=self.position)
        self.add_row(native, self.source_batch)
        capture_archive(period=self.source, schedule_id=self.schedule.pk, brigade=3,
                        access=self.clerk_access, temporary_slots=set())
        with self.assertRaisesMessage(ValidationError, 'подходят несколько архивов'):
            housing_suggestions(approved)
        approved.refresh_from_db()
        self.assertEqual(approved.source_id, archived.pk)
        self.assertEqual(approved.approvals.get().rows, approved.rows)

    def test_new_target_rule_moves_access_to_the_draft_but_preserves_the_original_archive_and_actual_stays(self):
        from copy import deepcopy
        from users.models import WatchRuleVersion
        from users.watch_rules import watch_rules_on

        archived = self.capture()
        project = self.prepare()
        original_snapshot, original_rows = deepcopy(archived.snapshot), deepcopy(project.rows)
        original_beds = list(EmployeeBedOccupancy.objects.order_by('pk').values_list('pk', 'physical_bed_id'))
        equipment = list(CrewPlanSlot.objects.order_by('pk').values_list('pk', 'equipment_id', 'employee_id'))
        rules = watch_rules_on(self.target.starts_on)
        rules[self.schedule.code][2] = 'a'
        WatchRuleVersion.objects.create(effective_from=self.target.starts_on, rules=rules, updated_by=self.clerk)
        for scope, owns_target in ((('1', '2'), True), (('3', '4'), False)):
            self.assertEqual(deputy_can_access_draft(project, scope), owns_target)
            self.assertEqual(deputy_watch_records(archives(), scope, archived=True).filter(pk=archived.pk).exists(),
                             not owns_target)
        with self.assertRaisesMessage(ValidationError, 'повторная сверка проекта'):
            self.prepare(draft_id=project.pk, revision=project.revision)
        archived.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(archived.snapshot, original_snapshot)
        self.assertEqual((project.source_id, project.rows), (archived.pk, original_rows))
        self.assertEqual(list(EmployeeBedOccupancy.objects.order_by('pk').values_list('pk', 'physical_bed_id')),
                         original_beds)
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values_list('pk', 'equipment_id', 'employee_id')),
                         equipment)

    def test_archived_watch_seat_and_its_fingerprint_survive_rule_edits_on_capture_day(self):
        from users.models import Role
        from users.watch_rules import save_watch_rules, watch_rule_editor
        from .watch_templates import store_watch_snapshot

        day = timezone.localdate()
        period = WatchPeriod.objects.create(name='Начало текущей вахты QA', starts_on=day, ends_on=day + timedelta(days=12),
                                           watch_composition=self.composition)
        self.period = period
        self._confirm_calendar()
        _, batch = self._confirmed_batch(period)
        self.add_row(self.returning, batch)
        role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        admin = EmployeeAccess.objects.create(employee=self.clerk, role=role, access_code='qa-watch-rules',
                                              status=EmployeeAccess.Status.ACTIVATED)

        def set_seat(seat):
            save_watch_rules(effective_from=day, changes={self.schedule.code: {2: seat}},
                             expected_revision=watch_rule_editor(day)['revision'], actor_access_id=admin.pk)

        def capture():
            with patch('settlement.watch_arrival.production_work_date', return_value=day):
                return capture_archive(period=period, schedule_id=self.schedule.pk, brigade=2, access=self.clerk_access,
                                       temporary_slots=set())

        original = capture()
        set_seat('')
        unassigned = capture()
        set_seat('a')
        updated = capture()
        self.assertEqual([r.snapshot['watch_seat'] for r in (original, unassigned, updated)], ['b', '', 'a'])
        equivalent = {**original.snapshot, 'watch_seat': 'a'}
        self.assertEqual(equivalent, updated.snapshot)
        self.assertNotEqual(original.fingerprint, updated.fingerprint)
        self.assertEqual(capture().pk, updated.pk)
        # A snapshot predating this field uses its own original date and signed schedule.
        earlier = self.capture()
        legacy = earlier.snapshot.copy()
        del legacy['watch_seat']
        historic, _ = store_watch_snapshot(legacy, earlier.name, earlier.work_date, earlier.saved_at,
                                           self.source, self.clerk_access)
        relevant = archives().filter(pk__in=[original.pk, unassigned.pk, updated.pk, historic.pk])
        for scope, expected in ((('1', '2'), {updated.pk}), (('3', '4'), {original.pk, historic.pk})):
            self.assertEqual(set(deputy_watch_records(relevant, scope, archived=True).values_list('pk', flat=True)), expected)

    def test_native_schedule_keeps_previous_archive_when_latest_period_has_no_capture(self):
        archived = self.capture()
        WatchPeriod.objects.create(name='Промежуточный период без снимка', watch_composition=self.composition,
                                   starts_on=self.source.ends_on + timedelta(days=1),
                                   ends_on=self.target.starts_on - timedelta(days=1), is_active=True)
        self.assertEqual(self.prepare().source_id, archived.pk)

    def test_three_roles_from_archive_to_reviewed_housing(self):
        clerk = self.login(self.clerk_access)
        timekeeper = self.login(self.timekeeper_access, timekeeper=True)
        deputy = self.login(self.deputy_access)
        archive_url = reverse('clerk_watch_arrivals')
        timekeeper_url = reverse('timekeeper_watch_arrivals')
        deputy_url = reverse('deputy_watch_arrivals')
        for client, url in ((clerk, archive_url), (timekeeper, timekeeper_url), (deputy, deputy_url)):
            self.assertContains(client.get(url), 'Архив вахт')
            self.assertEqual(Client().get(url).status_code, 403)
        response = clerk.post(archive_url, {'action':'capture', 'period':self.source.pk, 'schedule':self.schedule.pk, 'brigade':2}, follow=True)
        self.assertContains(response, 'Снимок бригады сохранён')
        self.dismiss()
        data = {'action':'create', 'period':self.target.pk, 'schedule':self.schedule.pk, 'brigade':2}
        self.assertEqual(clerk.post(archive_url, data).status_code, 403)
        self.assertContains(timekeeper.post(timekeeper_url, data, follow=True), 'Проект заезда рассчитан')
        draft = WatchArrivalDraft.objects.get()
        deputy_url += f'?draft={draft.pk}'
        archive_url += f'?draft={draft.pk}'
        self.assertEqual(clerk.get(archive_url).status_code, 404)
        self.assertIn('позже', draft.rows[str(self.late.pk)]['issue'])
        self.assertEqual(draft.rows[str(self.returning.pk)]['shift'], 'Ночь')
        self.assertEqual(draft.rows[str(self.returning.pk)]['equipment'], self.trucks[0].pk)
        self.assertEqual(self.prepare().revision, draft.revision)
        change = {'action':'replace', 'revision':draft.revision, 'newcomer':self.newcomer.pk, 'predecessor':self.departed.pk}
        self.assertEqual(timekeeper.post(f'{timekeeper_url}?draft={draft.pk}', change).status_code, 403)
        self.assertContains(deputy.post(deputy_url, change, follow=True), self.trucks[1].garage_number)
        draft.refresh_from_db()
        first_revision = draft.revision
        ArrivalRosterVersion._base_manager.filter(pk=self.target_version.pk).update(
            status=ArrivalRosterVersion.Status.SUPERSEDED, superseded_at=timezone.now(),
        )
        newer_version, newer_batch = self._confirmed_batch(self.target)
        self.add_row(self.returning, newer_batch)
        self.add_row(self.newcomer, newer_batch)
        self.add_row(self.late, newer_batch, arrival=self.target.starts_on + timedelta(days=2))
        self.assertEqual(deputy.post(deputy_url, {'action':'approve','revision':first_revision}).status_code, 400)
        self.assertEqual(deputy.post(deputy_url, {'action':'refresh','revision':first_revision}).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.roster_id, newer_version.pk)
        self.assertEqual(draft.decisions, {str(self.newcomer.pk): str(self.departed.pk)})
        self.assertEqual(deputy.post(deputy_url, {'action':'approve','revision':draft.revision}).status_code, 302)
        housing_screen = clerk.get(archive_url)
        self.assertContains(housing_screen, reverse('settlement_map') + '?bed=' + self.beds[1].stable_id)
        self.assertContains(housing_screen, 'Фактическое заселение оформляется отдельно')
        draft.refresh_from_db()
        suggestions = housing_suggestions(draft)
        self.assertEqual({row['bed'] for row in suggestions if not row['housing_issue']}, {bed.stable_id for bed in self.beds[:2]})
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 3)
        self.assertEqual(EquipmentAssignment.objects.count(), 0)
        self.assertEqual(CrewPlan.objects.count(), 1)
        start, _ = production_day_bounds(self.target.starts_on)
        EmployeeBedOccupancy.objects.create(
            resident=SettlementResident.objects.get(employee=self.late), physical_bed=self.beds[1],
            assignment_type='permanent', starts_at=start, settled_by=self.clerk,
        )
        blocked = next(row for row in housing_suggestions(draft) if row['bed'] == self.beds[1].stable_id)
        self.assertTrue(blocked['housing_issue'])

    def test_direct_housing_route_is_not_offered_or_accepted_for_equipment(self):
        direct = self._employee(
            'Инженер сразу к делопроизводителю', work_schedule=self.schedule, brigade_number=2,
            watch_composition=self.composition,
        )
        row = self._routing_row(employee=direct, batch=self.target_batch, route_state='to_clerk', role_code=None)
        ArrivalRosterRoutingRow._base_manager.filter(pk=row.pk).update(
            dates_snapshot={'arrival_on': self.target.starts_on.isoformat(),
                            'departure_on': self.target.ends_on.isoformat()},
        )
        self.capture()
        draft = self.prepare()
        deputy = self.login(self.deputy_access)
        url = f"{reverse('deputy_watch_arrivals')}?draft={draft.pk}"
        screen = deputy.get(url)
        self.assertContains(screen, 'Направлен непосредственно к делопроизводителю.')
        self.assertNotContains(screen, f'<option value="{direct.pk}">{direct.full_name}</option>')
        response = deputy.post(url, {
            'action': 'assign', 'revision': draft.revision, 'newcomer': direct.pk, 'equipment': self.trucks[0].pk,
        })
        self.assertContains(response, 'Сотрудник не направлен на расстановку техники', status_code=400)
        draft.refresh_from_db()
        self.assertEqual(draft.decisions, {})

    def test_temporary_slot_cannot_supply_permanent_replacement(self):
        slot = CrewPlanSlot.objects.get(employee=self.departed)
        capture_archive(period=self.source, schedule_id=self.schedule.pk, brigade=2, access=self.clerk_access,
                        temporary_slots={slot.pk})
        self.dismiss()
        draft = self.prepare()
        with self.assertRaisesMessage(ValidationError, 'постоянное рабочее место'):
            self.prepare(draft_id=draft.pk, revision=draft.revision, replacement=(str(self.newcomer.pk),str(self.departed.pk)))

    def test_newcomer_on_new_equipment_does_not_inherit_housing(self):
        self.capture()
        draft = self.prepare()
        equipment = Equipment.objects.create(equipment_type=self.trucks[0].equipment_type, garage_number='ARCH-NEW')
        with self.assertRaisesMessage(ValidationError, 'укажите конкретного предшественника'):
            self.prepare(draft_id=draft.pk, revision=draft.revision,
                         manual_equipment=(str(self.newcomer.pk), self.trucks[2].pk))
        draft = self.prepare(draft_id=draft.pk, revision=draft.revision,
                             manual_equipment=(str(self.newcomer.pk), equipment.pk))
        row = draft.rows[str(self.newcomer.pk)]
        self.assertEqual((row['equipment'], row['shift'], row['bed']), (equipment.pk, 'Ночь', ''))

    def test_revision_preserves_approval_and_requires_conflicting_manual_decision_review(self):
        self.capture()
        self.dismiss()
        draft = self.prepare()
        draft = self.prepare(draft_id=draft.pk, revision=draft.revision,
                             replacement=(str(self.newcomer.pk), str(self.departed.pk)))
        approved = self.prepare(draft_id=draft.pk, revision=draft.revision, approve=True, actor=self.deputy_access)
        history = WatchArrivalApproval.objects.get(draft=approved)
        self.assertEqual(self.prepare(draft_id=approved.pk, revision=approved.revision, revise=True).revision, approved.revision)
        batch = self.replace_roster()
        self.add_row(self.returning, batch)
        self.add_row(self.newcomer, batch, participation='not_arriving')
        self.add_row(self.late, batch, participation='not_arriving')
        with self.assertRaisesMessage(ValidationError, 'Утверждённый список изменился'):
            housing_suggestions(approved)
        clerk = self.login(self.clerk_access)
        timekeeper = self.login(self.timekeeper_access, timekeeper=True)
        query = f'?draft={approved.pk}'
        clerk_url = reverse('clerk_watch_arrivals') + query
        timekeeper_url = reverse('timekeeper_watch_arrivals') + query
        revise = {'action': 'revise', 'revision': approved.revision}
        self.assertEqual(clerk.post(clerk_url, revise).status_code, 403)
        self.assertContains(timekeeper.get(timekeeper_url), 'Начать пересмотр')
        self.assertContains(timekeeper.post(timekeeper_url, revise, follow=True), 'Изменения к последней утверждённой версии')
        revised = WatchArrivalDraft.objects.get(pk=approved.pk)
        self.assertEqual(revised.pk, approved.pk)
        self.assertIsNone(revised.approved_at)
        self.assertTrue(revised.rows[str(self.newcomer.pk)]['manual_conflict'])
        self.assertFalse(revised.rows[str(self.late.pk)]['dismissed'])
        self.assertEqual(housing_suggestions(revised), [])
        self.assertContains(clerk.get(clerk_url), 'Предложения по койкам приостановлены')
        self.assertContains(clerk.get(clerk_url + f'&version={history.revision}'), 'Историческая версия')
        self.assertEqual(timekeeper.post(timekeeper_url, {'action':'clear','revision':revised.revision,
                                                        'newcomer':self.newcomer.pk}).status_code, 403)
        self.assertEqual(self.prepare(draft_id=approved.pk, revision=approved.revision, revise=True).revision, revised.revision)
        with self.assertRaisesMessage(ValidationError, 'Разберите конфликтные'):
            self.prepare(draft_id=revised.pk, revision=revised.revision, approve=True, actor=self.deputy_access)
        revised = self.prepare(draft_id=revised.pk, revision=revised.revision, clear_decision=str(self.newcomer.pk))
        revised = self.prepare(draft_id=revised.pk, revision=revised.revision, approve=True, actor=self.deputy_access)
        self.assertIsNotNone(revised.approved_at)
        self.assertEqual(revised.approvals.count(), 2)
        self.assertEqual(WatchArrivalDraft.objects.count(), 1)
        history.refresh_from_db()
        self.assertEqual(history.rows, approved.rows)
        self.assertEqual(history.decisions, approved.decisions)

    def test_early_night_detects_previous_day_bed_conflict(self):
        self.capture()
        batch = self.replace_roster()
        early = self.target.starts_on - timedelta(days=1)
        self.add_row(self.returning, batch, arrival=early)
        draft = self.prepare()
        self.assertTrue(draft.rows[str(self.returning.pk)]['early_night'])
        approved = self.prepare(draft_id=draft.pk, revision=draft.revision, approve=True, actor=self.deputy_access)
        start, end = production_day_bounds(early)
        EmployeeBedOccupancy.objects.create(
            resident=SettlementResident.objects.get(employee=self.late), physical_bed=self.beds[0],
            assignment_type='permanent', starts_at=start, ends_at=end, settled_by=self.clerk,
        )
        self.assertTrue(housing_suggestions(approved)[0]['housing_issue'])

    def approve_returning(self):
        self.capture()
        self.dismiss()
        draft = self.prepare()
        return self.prepare(actor=self.deputy_access, draft_id=draft.pk, revision=draft.revision, approve=True)

    def transfer_request(self, draft):
        return (
            f"{reverse('deputy_watch_arrivals')}?draft={draft.pk}",
            {'action': 'transfer_crew', 'revision': draft.revision},
        )

    def test_crew_transfer_uses_existing_future_editor_and_repeat_preserves_manual_clear(self):
        draft = self.approve_returning()
        deputy = self.login(self.deputy_access)
        url, data = self.transfer_request(draft)
        self.assertContains(deputy.get(url), 'Перенести расстановку на вахту')
        self.assertFalse(CrewPlan.objects.filter(work_date=self.target.starts_on).exists())
        self.assertEqual(self.login(self.clerk_access).post(url, data).status_code, 403)
        moved = deputy.post(url, data)
        self.assertEqual(moved.status_code, 302, moved.content)
        plan = CrewPlan.objects.get(work_date=self.target.starts_on)
        slot = plan.slots.get(equipment=self.trucks[0], shift_type='night')
        self.assertEqual(slot.employee, self.returning)
        self.assertEqual(plan.status, CrewPlanStatus.DRAFT)
        self.assertEqual(EquipmentAssignment.objects.count(), 0)
        editor = deputy.get(moved.url)
        self.assertEqual(editor.context['planning_payload']['plan']['id'], plan.pk)
        self.assertTrue(editor.context['planning_payload']['plan']['editable'])
        self.assertFalse(editor.context['planning_payload']['endpoints']['publish'])
        edit = deputy.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': plan.pk, 'equipment_id': self.trucks[0].pk, 'shift_type': 'night',
            'expected_version': plan.version,
        }, content_type='application/json')
        self.assertEqual(edit.status_code, 200, edit.content)
        self.assertEqual(deputy.post(url, data).status_code, 302)
        slot.refresh_from_db()
        self.assertIsNone(slot.employee_id)
        self.assertEqual(CrewPlan.objects.filter(work_date=self.target.starts_on).count(), 1)

    def test_two_deputies_edit_only_their_own_transferred_brigade_project(self):
        draft = self.approve_returning()
        other = self._employee('Другой заместитель')
        DeputySeat.objects.update_or_create(code='a', defaults={'employee': other})
        access = EmployeeAccess.objects.create(
            employee=other, role=self.deputy_role, access_code='qa-other', status=EmployeeAccess.Status.ACTIVATED,
        )
        deputy, visitor = self.login(self.deputy_access), self.login(access)
        url, data = self.transfer_request(draft)
        moved = deputy.post(url, data)
        self.assertEqual(moved.status_code, 302)
        owner = deputy.get(moved.url).context['planning_payload']
        preview = visitor.get(moved.url).context['planning_payload']
        self.assertTrue(owner['plan']['editable'])
        self.assertFalse(preview['plan']['editable'])
        self.assertEqual(preview['endpoints'], {})
        change = {
            'plan_id': owner['plan']['id'], 'expected_version': owner['plan']['version'],
            'equipment_id': self.trucks[0].pk, 'shift_type': 'night',
        }
        slot = reverse('deputy_mining_manager_slot')
        self.assertEqual(visitor.post(slot, change, content_type='application/json').status_code, 403)
        self.assertEqual(deputy.post(slot, change, content_type='application/json').status_code, 200)

    def test_crew_transfer_conflict_and_replaced_roster_do_not_overwrite(self):
        draft = self.approve_returning()
        deputy = self.login(self.deputy_access)
        url, data = self.transfer_request(draft)
        plan, _ = get_or_create_crew_draft(role=self.driver_role, work_date=self.target.starts_on)
        slot = plan.slots.get(equipment=self.trucks[0], shift_type='night')
        slot.employee = self.newcomer
        slot.save(update_fields=['employee'])
        self.assertContains(deputy.get(url), 'место уже занято')
        blocked = deputy.post(url, data)
        self.assertContains(blocked, 'место уже занято', status_code=400)
        slot.refresh_from_db()
        self.assertEqual(slot.employee, self.newcomer)
        self.replace_roster()
        stale = deputy.post(url, data)
        self.assertContains(stale, 'Утверждённый список изменился', status_code=400)
        self.assertEqual(CrewPlan.objects.filter(work_date=self.target.starts_on).count(), 1)

    def project_checkin_request(self, draft):
        row = next(row for row in housing_suggestions(draft) if row['employee_id'] == str(self.returning.pk))
        url = project_checkin_url(draft, row)
        token = parse_qs(urlsplit(url).query)['arrival_project'][0]
        return url, dict(bed_stable_id=row['bed'], subject=f'employee:{self.returning.pk}',
                         arrival=row['arrival'], departure=row['departure'], arrival_project=token)

    def test_prefilled_checkin_requires_explicit_save_and_rechecks_reserve(self):
        draft = self.approve_returning()
        url, data = self.project_checkin_request(draft)
        clerk = self.login(self.clerk_access)
        self.assertNotContains(self.login(self.deputy_access).get(url, follow=True), 'settlement-project-checkin')
        response = clerk.get(url)
        self.assertEqual(response.context['project_checkin']['subject'], data['subject'])
        self.assertEqual(response.context['project_checkin']['arrival'], data['arrival'])
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 3)
        today, _ = production_day_bounds(self.target.starts_on)
        with patch('django.utils.timezone.now', return_value=today + timedelta(hours=1)):
            clerk = self.login(self.clerk_access)
            opened = clerk.post(reverse('settlement_clerk_shift_open'))
            self.assertEqual(opened.status_code, 200, opened.content)
            acquired = clerk.post(reverse('settlement_control_acquire'))
            self.assertEqual(acquired.status_code, 200, acquired.content)
            SettlementBedReserve.objects.create(physical_bed=self.beds[0], created_by_access=self.clerk_access)
            posted = clerk.post(reverse('settlement_bed_checkin'), data, content_type='application/json')
            self.assertIn('резерве', posted.json()['error'])
            self.assertEqual(EmployeeBedOccupancy.objects.count(), 3)
            SettlementBedReserve.objects.all().delete()
            success = clerk.post(reverse('settlement_bed_checkin'), data, content_type='application/json')
            self.assertEqual(success.status_code, 201, success.content)
            occupancy = EmployeeBedOccupancy.objects.get(
                physical_bed=self.beds[0], starts_at=today + timedelta(hours=1),
            )
            self.assertEqual(occupancy.resident.employee_id, self.returning.pk)
            repeated = clerk.post(reverse('settlement_bed_checkin'), data, content_type='application/json')
            self.assertNotEqual(repeated.status_code, 201)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 4)

    def test_open_project_checkin_rejects_replaced_roster_on_confirmation(self):
        draft = self.approve_returning()
        url, data = self.project_checkin_request(draft)
        clerk = self.login(self.clerk_access)
        self.assertIsNotNone(clerk.get(url).context['project_checkin'])
        self.replace_roster()
        self.assertContains(clerk.get(url), 'Утверждённый список изменился')
        today, _ = production_day_bounds(self.target.starts_on)
        with patch('django.utils.timezone.now', return_value=today + timedelta(hours=1)):
            clerk = self.login(self.clerk_access)
            opened = clerk.post(reverse('settlement_clerk_shift_open'))
            self.assertEqual(opened.status_code, 200, opened.content)
            acquired = clerk.post(reverse('settlement_control_acquire'))
            self.assertEqual(acquired.status_code, 200, acquired.content)
            posted = clerk.post(reverse('settlement_bed_checkin'), data, content_type='application/json')
        self.assertIn('Утверждённый список изменился', posted.json()['error'])
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 3)

    def test_project_missing_departure_is_not_guessed(self):
        row = self.target_batch.rows.get(employee=self.returning)
        ArrivalRosterRoutingRow._base_manager.filter(pk=row.pk).update(dates_snapshot={
            'arrival_on': self.target.starts_on.isoformat(),
        })
        draft = self.approve_returning_with_replacement()
        url, data = self.project_checkin_request(draft)
        clerk = self.login(self.clerk_access)
        self.assertEqual(clerk.get(url).context['project_checkin']['departure'], '')
        self.assertEqual(data['departure'], '')
        today, _ = production_day_bounds(self.target.starts_on)
        with patch('django.utils.timezone.now', return_value=today + timedelta(hours=1)):
            clerk = self.login(self.clerk_access)
            opened = clerk.post(reverse('settlement_clerk_shift_open'))
            self.assertEqual(opened.status_code, 200, opened.content)
            acquired = clerk.post(reverse('settlement_control_acquire'))
            self.assertEqual(acquired.status_code, 200, acquired.content)
            missing = clerk.post(reverse('settlement_bed_checkin'), data, content_type='application/json')
            self.assertIn('недостающие даты', missing.json()['error'])
            success = clerk.post(reverse('settlement_bed_checkin'), {
                **data, 'departure': self.target.ends_on.isoformat(),
            }, content_type='application/json')
        self.assertEqual(success.status_code, 201, success.content)

    def approve_returning_with_replacement(self):
        self.capture()
        self.dismiss()
        draft = self.prepare()
        draft = self.prepare(actor=self.deputy_access, draft_id=draft.pk, revision=draft.revision,
                             replacement=(str(self.newcomer.pk), str(self.departed.pk)))
        return self.prepare(actor=self.deputy_access, draft_id=draft.pk, revision=draft.revision, approve=True)

    def test_watch_publication_covers_personal_dates_and_keeps_unrelated_and_unchanged_assignments(self):
        newcomer_row = self.target_batch.rows.get(employee=self.newcomer)
        early_departure = self.target.starts_on + timedelta(days=4)
        ArrivalRosterRoutingRow._base_manager.filter(pk=newcomer_row.pk).update(dates_snapshot={
            'arrival_on': self.target.starts_on.isoformat(), 'departure_on': early_departure.isoformat(),
        })
        other = self._employee('Другая бригада', work_schedule=self.schedule, brigade_number=1,
                               watch_composition=self.composition, personnel_position=self.position,
                               base_specialization=self.driver_specialization)
        foreign_assignment = EquipmentAssignment.objects.create(
            employee=other, equipment=self.trucks[2], role=self.driver_role, shift_type='day',
            status='accepted', accepted_at=timezone.now(),
        )
        draft = self.approve_returning_with_replacement()
        url, data = self.transfer_request(draft)
        deputy = self.login(self.deputy_access)
        transfer = deputy.post(url, data)
        self.assertEqual(transfer.status_code, 302, transfer.content)
        model = CrewPlan.objects.get(work_date=self.target.starts_on, status=CrewPlanStatus.DRAFT)
        repeated = deputy.post(url, {**data, 'work_date': (self.target.starts_on + timedelta(days=1)).isoformat()})
        self.assertEqual(repeated.status_code, 302, repeated.content)
        self.assertEqual(CrewPlan.objects.filter(status=CrewPlanStatus.DRAFT).count(), 1)
        self.assertEqual(EquipmentAssignment.objects.count(), 1)

        operation = reverse('deputy_mining_manager_publish')
        def publish(client, plan, *, versions=None):
            return client.post(operation, {
                'plan_id': plan.pk, 'expected_version': plan.version, 'watch_versions': versions,
            }, content_type='application/json')

        self.assertNotEqual(publish(deputy, model, versions={str(model.pk): model.version}).status_code, 200)
        first_night, _ = production_shift_bounds(self.target.starts_on, 'night')
        with patch('django.utils.timezone.now', return_value=first_night):
            deputy = self.login(self.deputy_access)
            current = deputy.get(transfer.url).context['planning_payload']
            self.assertEqual(current['plan']['watch_publication']['ends_on'], self.target.ends_on.isoformat())
            self.assertEqual(EquipmentAssignment.objects.count(), 1)
            with self.assertRaisesMessage(ValidationError, 'Опубликовать на вахту'):
                publish_crew_plan(plan=model, expected_version=model.version)
            versions = current['plan']['watch_publication']['versions']
            published = publish(deputy, model, versions=versions)
            self.assertEqual(published.status_code, 200, published.content)
            self.assertNotEqual(publish(deputy, model, versions=versions).status_code, 200)
            returning = get_active_equipment_assignment(self.returning)
            short = get_active_equipment_assignment(self.newcomer)
            self.assertEqual(returning.watch_period, self.target)
            self.assertEqual(returning.planned_ends_at, production_shift_bounds(self.target.ends_on, 'night')[1])
            self.assertEqual(short.planned_ends_at, production_shift_bounds(early_departure, 'night')[1])
            self.assertIsNone(get_active_equipment_assignment(self.late))
            self.assertEqual(get_active_equipment_assignment(other).pk, foreign_assignment.pk)
        self.assertEqual(EquipmentAssignment.objects.count(), 3)

        after_midnight = first_night + timedelta(hours=8)
        with patch('django.utils.timezone.now', return_value=after_midnight):
            self.assertEqual(get_active_equipment_assignment(self.returning).pk, returning.pk)
            self.assertEqual(production_work_date(), self.target.starts_on)
        middle = first_night + timedelta(days=2)
        with patch('django.utils.timezone.now', return_value=middle):
            self.assertEqual(get_active_equipment_assignment(self.returning).pk, returning.pk)
            snapshot = capture_archive(period=self.target, schedule_id=self.schedule.pk, brigade=2,
                                       access=self.clerk_access, temporary_slots=set())
            self.assertEqual(snapshot.snapshot['entries'][str(self.returning.pk)]['work'][0]['equipment'],
                             self.trucks[0].pk)
            deputy = self.login(self.deputy_access)
            placement = deputy.get(reverse('deputy_mining_manager_placement'))
            middle_plan = placement.context['planning_payload']['plan']
            moved = deputy.post(reverse('deputy_mining_manager_slot'), {
                'plan_id': middle_plan['id'], 'expected_version': middle_plan['version'], 'employee_id': self.returning.pk,
                'equipment_id': self.trucks[2].pk, 'shift_type': 'night',
            }, content_type='application/json')
            self.assertEqual(moved.status_code, 200, moved.content)
            saved = publish(deputy, CrewPlan.objects.get(pk=middle_plan['id']))
            self.assertEqual(saved.status_code, 200, saved.content)
            replacement = get_active_equipment_assignment(self.returning)
            self.assertNotEqual(replacement.pk, returning.pk)
            self.assertEqual(replacement.equipment, self.trucks[2])
            self.assertEqual(replacement.planned_ends_at, returning.planned_ends_at)
            self.assertEqual(get_active_equipment_assignment(self.newcomer).pk, short.pk)
            self.assertEqual(get_active_equipment_assignment(other).pk, foreign_assignment.pk)
            point_plan = deputy.get(reverse('deputy_mining_manager_placement')).context['planning_payload']['plan']
            add_late = deputy.post(reverse('deputy_mining_manager_slot'), {
                'plan_id': point_plan['id'], 'expected_version': point_plan['version'], 'employee_id': self.late.pk,
                'equipment_id': self.trucks[0].pk, 'shift_type': 'day',
            }, content_type='application/json')
            self.assertEqual(add_late.status_code, 200, add_late.content)
            confirmation = publish(deputy, CrewPlan.objects.get(pk=point_plan['id']))
            self.assertEqual(confirmation.status_code, 200, confirmation.content)
            late_assignment = get_active_equipment_assignment(self.late)
            self.assertEqual(late_assignment.accepted_at, middle)
            self.assertEqual(late_assignment.planned_ends_at, production_shift_bounds(self.target.ends_on, 'day')[1])
            self.assertEqual(get_active_equipment_assignment(self.returning).pk, replacement.pk)
            self.assertEqual(get_active_equipment_assignment(self.newcomer).pk, short.pk)
        self.assertEqual(EmployeeBedOccupancy.objects.count(), 3)

        with patch('django.utils.timezone.now', return_value=short.planned_ends_at):
            self.assertIsNone(get_active_equipment_assignment(self.newcomer))
            self.assertEqual(get_active_equipment_assignment(self.returning).pk, replacement.pk)
        closing_day = late_assignment.planned_ends_at
        with patch('django.utils.timezone.now', return_value=closing_day - timedelta(seconds=1)):
            board = get_or_create_crew_draft(role=self.driver_role, work_date=self.target.ends_on)[0]
            self.assertEqual(board.slots.get(equipment=self.trucks[0], shift_type='day').employee_id, self.late.pk)
        with patch('django.utils.timezone.now', return_value=closing_day):
            refreshed = get_or_create_crew_draft(role=self.driver_role, work_date=self.target.ends_on)[0]
            self.assertEqual(refreshed.pk, board.pk)
            self.assertGreater(refreshed.version, board.version)
            self.assertIsNone(refreshed.slots.get(equipment=self.trucks[0], shift_type='day').employee_id)
            self.assertIsNone(get_active_equipment_assignment(self.late))
        with patch('django.utils.timezone.now', return_value=returning.planned_ends_at - timedelta(seconds=1)):
            self.assertEqual(get_active_equipment_assignment(self.returning).pk, replacement.pk)
        with patch('django.utils.timezone.now', return_value=returning.planned_ends_at):
            self.assertIsNone(get_active_equipment_assignment(self.returning))
            self.assertEqual(get_active_equipment_assignment(other).pk, foreign_assignment.pk)

    def test_republish_reconfirms_only_changed_roster_dates(self):
        draft = self.approve_returning_with_replacement()
        deputy = self.login(self.deputy_access)
        url, data = self.transfer_request(draft)
        transferred = deputy.post(url, data)
        self.assertEqual(transferred.status_code, 302)
        start, _ = production_shift_bounds(self.target.starts_on, 'night')
        publish_url = reverse('deputy_mining_manager_publish')
        placement_url = reverse('deputy_mining_manager_placement')
        with patch('django.utils.timezone.now', return_value=start):
            deputy = self.login(self.deputy_access)
            plan = deputy.get(transferred.url).context['planning_payload']['plan']
            first = deputy.post(publish_url, {
                'plan_id': plan['id'], 'expected_version': plan['version'],
                'watch_versions': plan['watch_publication']['versions'],
            }, content_type='application/json')
            self.assertEqual(first.status_code, 200, first.content)
        unchanged = get_active_equipment_assignment(self.returning)
        changed = get_active_equipment_assignment(self.newcomer)
        self.assertEqual(EquipmentAssignment.objects.count(), 2)
        original = self.target_version
        batch = self.replace_roster()
        ArrivalRosterVersion._base_manager.filter(pk=batch.arrival_roster_version_id).update(based_on_version=original)
        retained_row = self.add_row(self.returning, batch)
        revised_row = self.add_row(self.newcomer, batch)
        shorter = self.target.ends_on - timedelta(days=1)
        ArrivalRosterRoutingRow._base_manager.filter(pk=revised_row.pk).update(
            dates_snapshot={'arrival_on': self.target.starts_on.isoformat(), 'departure_on': shorter.isoformat()},
        )
        for participant in (retained_row, revised_row):
            self._insert(ArrivalRosterRoutingEvent(
                routing_row=participant, event_type=ArrivalRosterRoutingEvent.EventType.SENT_TO_DEPUTY,
                actor_access=self.timekeeper_access,
            ))
        self._insert(ArrivalRosterRoutingEvent(
            routing_row=retained_row, event_type=ArrivalRosterRoutingEvent.EventType.OFFICIAL_ASSIGNMENT_PUBLISHED,
            actor_access=self.deputy_access, crew_plan_slot_id=unchanged.source_crew_plan_slot_id,
            equipment_assignment=unchanged,
        ))
        old_assignment_state = list(EquipmentAssignment.objects.filter(pk=unchanged.pk).values())
        occupied = list(EmployeeBedOccupancy.objects.order_by('pk').values())
        moment = start + timedelta(minutes=10)
        with patch('django.utils.timezone.now', return_value=moment):
            deputy = self.login(self.deputy_access)
            publication_counts = []
            for published in (True, False, False):
                plan = deputy.get(placement_url).context['planning_payload']['plan']
                response = deputy.post(publish_url, {
                    'plan_id': plan['id'], 'expected_version': plan['version'],
                }, content_type='application/json')
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['published'], published)
                publication_counts.append(CrewPlan.objects.filter(
                    work_date=self.target.starts_on, role=self.driver_role,
                    status__in=[CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED],
                ).count())
            self.assertEqual(publication_counts, [2, 2, 2])
            updated = get_active_equipment_assignment(self.newcomer)
        changed.refresh_from_db()
        self.assertEqual(changed.ended_at, moment)
        self.assertEqual(updated.planned_ends_at, production_shift_bounds(shorter, 'night')[1])
        self.assertEqual(updated.equipment_id, changed.equipment_id)
        self.assertEqual(EquipmentAssignment.objects.count(), 3)
        self.assertEqual(list(EquipmentAssignment.objects.filter(pk=unchanged.pk).values()), old_assignment_state)
        self.assertEqual(list(EmployeeBedOccupancy.objects.order_by('pk').values()), occupied)
        self.assertEqual(revised_row.events.order_by('-pk').first().equipment_assignment_id, updated.pk)
        self.assertEqual(retained_row.events.order_by('-pk').first().equipment_assignment_id, unchanged.pk)

    def test_changed_roster_after_watch_transfer_blocks_explicit_publication(self):
        draft = self.approve_returning()
        deputy = self.login(self.deputy_access)
        url, data = self.transfer_request(draft)
        moved = deputy.post(url, data)
        self.assertEqual(moved.status_code, 302)
        day, _ = production_day_bounds(self.target.starts_on)
        with patch('django.utils.timezone.now', return_value=day):
            deputy = self.login(self.deputy_access)
            plan = deputy.get(moved.url).context['planning_payload']['plan']
            self.replace_roster()
            blocked = deputy.post(reverse('deputy_mining_manager_publish'), {
                'plan_id': plan['id'], 'expected_version': plan['version'],
                'watch_versions': plan['watch_publication']['versions'],
            }, content_type='application/json')
            self.assertIn('Утверждённый список изменился', blocked.json()['error'])
            self.assertFalse(EquipmentAssignment.objects.exists())

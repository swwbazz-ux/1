from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, close_old_connections, connection, connections, transaction
from django.db.transaction import TransactionManagementError
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from .models import AdminActionLog, Employee, EmployeeAccess, Role, WatchRuleState, WatchRuleVersion, WorkSchedule
from .schedule_watches import SEAT_BY_BRIGADE
from .watch_rules import (
    lock_watch_rules_for_placement, save_watch_rules, watch_rule_editor, watch_rules_for_dates, watch_rules_on,
    watch_seat_for,
)


def admin_access():
    role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
    employee = Employee.objects.create(full_name='Администратор правил QA', status=Employee.Status.ACTIVE)
    return EmployeeAccess.objects.create(employee=employee, role=role, access_code='qa-watch-rules',
                                         status=EmployeeAccess.Status.ACTIVATED)


class WatchRulesTests(TestCase):
    def setUp(self):
        self.admin = admin_access()
        self.today = timezone.localdate()
        self.later = self.today + timedelta(days=30)
        self.new = WorkSchedule.objects.create(code='qa_schedule_17', name='График №17 QA', brigade_count=0)

    def save(self, day, changes):
        return save_watch_rules(effective_from=day, changes=changes, expected_revision=watch_rule_editor(day)['revision'],
                                actor_access_id=self.admin.pk)

    def test_baseline_and_bulk_dates_match_individual_rules_with_one_query(self):
        self.assertEqual(watch_rules_on(self.today), SEAT_BY_BRIGADE)
        self.save(self.today, {self.new.code: {0: 'b'}})
        self.save(self.later, {'schedule_12': {2: 'a'}})
        days = [self.today - timedelta(days=1), self.today, self.today + timedelta(days=1),
                self.later, self.later + timedelta(days=100)]
        with self.assertNumQueries(1):
            batch = watch_rules_for_dates([*reversed(days), self.later])
        self.assertEqual(batch, {day: watch_rules_on(day) for day in days})
        with self.assertNumQueries(0):
            self.assertEqual(watch_rules_for_dates([]), {})
        self.assertEqual(watch_seat_for(batch[days[0]], self.new.code, None), '')
        self.assertEqual(watch_seat_for(batch[self.today], self.new.code, None), 'b')
        self.assertEqual(watch_seat_for(batch[self.today], 'schedule_12', None), '')
        self.assertEqual(watch_seat_for(batch[self.later], 'schedule_12', '2'), 'a')
        self.assertEqual(watch_seat_for(batch[self.later], 'unknown', 2), '')

    def test_earlier_new_whole_schedule_and_independent_brigades_flow_through_future_decisions(self):
        self.save(self.later, {'schedule_12': {1: 'a'}})
        self.save(self.later, {'schedule_12': {3: 'b'}})
        original = WatchRuleVersion.objects.get(pk=self.later)
        self.save(self.today, {self.new.code: {0: 'b'}, 'schedule_12': {1: 'a', 2: 'a'}})
        january = watch_rules_on(self.later)
        self.assertEqual(january['schedule_12'], {1: 'a', 2: 'a', 3: 'b', 4: 'a'})
        self.assertEqual(january[self.new.code], {0: 'b'})
        # A temporary agreement between today's map and a scheduled choice must not erase that choice.
        self.save(self.today, {'schedule_12': {1: 'b'}})
        self.assertEqual(watch_rules_on(self.today)['schedule_12'][1], 'b')
        self.assertEqual(watch_rules_on(self.later)['schedule_12'][1], 'a')
        self.assertEqual(WatchRuleVersion.objects.get(pk=self.later).updated_at, original.updated_at)
        self.assertEqual(AdminActionLog.objects.filter(action_code='watch_rules_changed', actor=self.admin.employee).count(), 4)

    def test_whole_schedule_change_replays_future_split_and_preserves_future_whole_choice(self):
        self.save(self.later, {'schedule_12': {3: 'b'}})
        self.save(self.today, {'schedule_12': {0: 'a'}})
        self.assertEqual(watch_rules_on(self.today)['schedule_12'], {0: 'a'})
        self.assertEqual(watch_rules_on(self.later)['schedule_12'], {1: 'a', 2: 'a', 3: 'b', 4: 'a'})
        self.save(self.later, {'schedule_12': {0: 'b'}})
        self.save(self.today, {'schedule_12': {0: '', '2': 'b', '4': 'a'}})
        self.assertEqual(watch_rules_on(self.today)['schedule_12'], {2: 'b', 4: 'a'})
        self.assertEqual(watch_rules_on(self.later)['schedule_12'], {0: 'b'})
        self.save(self.later, {'schedule_12': {0: ''}})
        self.assertNotIn('schedule_12', watch_rules_on(self.later))

    def test_explicit_future_clear_applies_to_the_entire_schedule(self):
        schedule = WorkSchedule.objects.create(code='qa_explicit_clear', name='Раздельный QA', brigade_count=2)
        self.save(self.today, {schedule.code: {1: 'b'}})
        self.save(self.later, {schedule.code: None})
        self.save(self.today, {schedule.code: {2: 'a'}})
        self.assertEqual(watch_rules_on(self.today)[schedule.code], {1: 'b', 2: 'a'})
        self.assertNotIn(schedule.code, watch_rules_on(self.later))

    def test_archived_and_hidden_cells_survive_unrelated_updates(self):
        schedule = WorkSchedule.objects.create(code='qa_archiving', name='Убираемый QA', brigade_count=3)
        self.save(self.today, {schedule.code: {3: 'a'}})
        schedule.is_active = False
        schedule.save(update_fields=['is_active'])
        self.assertNotIn(schedule.code, {row['code'] for row in watch_rule_editor(self.today)['schedules']})
        self.save(self.later, {self.new.code: {'0': 'b'}})
        self.assertEqual(watch_rules_on(self.later)[schedule.code], {3: 'a'})
        with self.assertRaises(ValidationError):
            self.save(self.later, {schedule.code: {3: 'b'}})
        before = watch_rule_editor(self.today)
        self.assertFalse(self.save(self.today, {self.new.code: {}}))
        self.assertEqual(before['revision'], watch_rule_editor(self.today)['revision'])

    def test_existing_full_snapshot_recovers_independent_future_edits_and_its_author(self):
        source = Employee.objects.create(full_name='Автор исходной настройки QA', status=Employee.Status.ACTIVE)
        imported = watch_rules_on(self.later)
        imported['schedule_12'][4] = 'b'
        original = WatchRuleVersion.objects.create(effective_from=self.later, rules=imported, updated_by=source)
        self.save(self.today, {self.new.code: {0: 'a'}, 'schedule_12': {1: 'a', 4: 'b'}})
        self.save(self.today, {'schedule_12': {4: 'a'}})
        january = watch_rules_on(self.later)
        self.assertEqual(january[self.new.code], {0: 'a'})
        self.assertEqual(january['schedule_12'], {1: 'a', 2: 'b', 3: 'a', 4: 'b'})
        restored = WatchRuleVersion.objects.get(pk=self.later)
        self.assertEqual((restored.updated_by_id, restored.updated_at), (source.pk, original.updated_at))

    def test_global_revision_past_dates_privileges_and_malformed_cells(self):
        old_revision = watch_rule_editor(self.today)['revision']
        self.save(self.later, {self.new.code: {0: 'a'}})
        with self.assertRaises(ValidationError) as error:
            save_watch_rules(effective_from=self.today, changes={}, expected_revision=old_revision, actor_access_id=self.admin.pk)
        self.assertEqual(error.exception.code, 'stale_watch_rules')
        for invalid in ({self.new.code: {1: 'a'}}, {'unknown': {0: 'b'}}, {'schedule_12': {1: 'x'}},
                        {'schedule_12': {0: 'a', 2: 'a'}}, {'schedule_12': {1: 'a', '1': 'b'}},
                        {'schedule_12': {'+2': 'a'}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                self.save(self.today, invalid)
        with self.assertRaises(ValidationError):
            self.save(self.today - timedelta(days=1), {self.new.code: {0: 'b'}})
        self.admin.role = Role.objects.create(code='qa-rules-reader', name='Только чтение QA')
        self.admin.save(update_fields=['role'])
        with self.assertRaises(ValidationError):
            self.save(self.today, {self.new.code: {0: 'b'}})
        self.assertEqual(WatchRuleVersion.objects.count(), 1)
        self.assertEqual(WatchRuleState.objects.get().revision, 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WatchRuleVersion.objects.create(effective_from=self.later, rules={}, updated_by=self.admin.employee)


@skipUnlessDBFeature('has_select_for_update')
class WatchRulesConcurrencyTests(TransactionTestCase):
    def test_placement_read_locks_coexist_and_writer_waits_until_placement_finishes(self):
        admin = admin_access()
        WatchRuleState.objects.get_or_create(key=1)
        day = timezone.localdate()
        with self.assertRaises(TransactionManagementError):
            lock_watch_rules_for_placement()

        def lock_in_another_transaction(*, write):
            close_old_connections()
            try:
                with transaction.atomic():
                    # Bound the incompatible writer below; a second FOR SHARE succeeds immediately.
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    if write:
                        return save_watch_rules(effective_from=day, changes={'schedule_12': {1: 'a'}},
                                                expected_revision='0', actor_access_id=admin.pk)
                    lock_watch_rules_for_placement()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                lock_watch_rules_for_placement()
                pool.submit(lock_in_another_transaction, write=False).result(timeout=10)
                with self.assertRaises(OperationalError) as error:
                    pool.submit(lock_in_another_transaction, write=True).result(timeout=10)
                self.assertEqual(error.exception.__cause__.sqlstate, '55P03')
            self.assertTrue(pool.submit(lock_in_another_transaction, write=True).result(timeout=10))
        self.assertEqual(WatchRuleState.objects.get().revision, 1)

    def test_concurrent_first_changes_on_different_dates_only_accept_one_global_revision(self):
        admin = admin_access()
        WatchRuleState.objects.get_or_create(key=1)
        today = timezone.localdate()
        revision = watch_rule_editor(today)['revision']
        barrier = Barrier(2)

        def save(day):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                save_watch_rules(effective_from=day, changes={'schedule_12': {1: 'a'}},
                                 expected_revision=revision, actor_access_id=admin.pk)
                return 'saved'
            except ValidationError as error:
                return error.code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, (today, today + timedelta(days=1))))
        self.assertCountEqual(results, ['saved', 'stale_watch_rules'])
        self.assertEqual(WatchRuleVersion.objects.count(), 1)

from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from .models import Employee, WorkSchedule
from .schedule_watches import WATCH_BY_BRIGADE
from .oup_excel import _schedule


class WatchScheduleCatalogueTests(TestCase):
    def test_check_and_idempotent_add_preserve_employee_and_schedule_ids(self):
        schedules = WorkSchedule.objects.filter(code__in=('schedule_11', 'schedule_12'))
        original_ids = dict(schedules.values_list('code', 'pk'))
        employee = Employee.objects.create(full_name='Проверка Справочника', work_schedule_id=original_ids['schedule_12'],
                                           brigade_number=1)
        with self.assertRaises(CommandError):
            call_command('check_watch_schedules', stdout=StringIO())
        for _ in range(2):
            call_command('check_watch_schedules', add_missing=True, stdout=StringIO())
        call_command('check_watch_schedules', stdout=StringIO())
        self.assertEqual(dict(schedules.values_list('code', 'pk')), original_ids)
        self.assertEqual(WorkSchedule.objects.filter(code__in=WATCH_BY_BRIGADE).count(), 4)
        employee.refresh_from_db()
        self.assertEqual((employee.work_schedule_id, employee.brigade_number), (original_ids['schedule_12'], 1))

    def test_existing_slash_schedule_with_another_code_requires_reconciliation(self):
        WorkSchedule.objects.create(code='legacy', name='График № 12/1', brigade_count=4)
        with self.assertRaises(CommandError):
            call_command('check_watch_schedules', add_missing=True, stdout=StringIO())
        self.assertFalse(WorkSchedule.objects.filter(code='schedule_11_1_2026').exists())

    def test_duplicate_plain_schedule_without_number_sign_requires_reconciliation(self):
        WorkSchedule.objects.create(code='legacy_plain', name='График работы 12', brigade_count=4)
        with self.assertRaisesMessage(CommandError, 'График №12: требуется сверка'):
            call_command('check_watch_schedules', add_missing=True, stdout=StringIO())
        self.assertFalse(WorkSchedule.objects.filter(code='schedule_12_1_2026').exists())

    def test_import_of_new_employee_rejects_an_overlong_schedule_before_writing(self):
        schedule = WorkSchedule.objects.create(code='long', name='А' * 128, brigade_count=2)
        with self.assertRaisesMessage(ValidationError, Employee.SCHEDULE_TOO_LONG):
            _schedule(f'{schedule.name} Бригада №1', {schedule.name.casefold(): schedule})

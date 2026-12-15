from datetime import timedelta

from django.template import Context, Template
from django.test import TestCase
from django.utils import timezone

from settlement.models import HousingPreparation
from shifts.models import EmployeeShift, WatchPeriod
from users.models import ContractorOrganization, Employee, EmployeeAccess, Role
from users.newcomers import FIRST, NEW, first_watches, newcomer_labels


class NewcomerTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.today = timezone.localdate(self.now)
        self.worker = Employee.objects.create(
            full_name='Тестовый Сотрудник', hired_at=self.today - timedelta(days=95),
            status=Employee.Status.ACTIVE,
        )

    def shift(self, days, period=None):
        opened = self.now - timedelta(days=days)
        return EmployeeShift.objects.create(
            employee=self.worker, opened_at=opened, closed_at=opened + timedelta(hours=1),
            shift_type='day', watch_period=period,
        )

    def test_wait_is_unlimited_and_only_active_hired_staff_qualify(self):
        for fields in (
            {'hired_at': None}, {'hired_at': self.today + timedelta(days=1)},
            {'status': 'dismissed'}, {'is_active': False}, {
                'employment_type': 'contractor', 'contractor_access_from': self.today,
                'contractor_access_until': self.today,
                'contractor_organization': ContractorOrganization.objects.create(name='Подрядчик'),
            },
            {'dismissed_at': self.today},
        ):
            Employee.objects.create(**{'full_name': 'Пример', 'hired_at': self.today, **fields})
        self.shift(100)  # Previous employment.
        self.shift(-1)
        self.assertEqual(newcomer_labels(), {self.worker.pk: NEW})

    def test_hiring_labels_in_employee_list_and_on_bed(self):
        template = Template('{% load newcomers %}{% newcomer pk %}{% newcomer pk compact=True %}')
        for sex, full, short in (
            (Employee.Sex.MALE, 'Вновь принят', 'Принят'),
            (Employee.Sex.FEMALE, 'Вновь принята', 'Принята'),
        ):
            self.worker.sex = sex
            self.worker.save(update_fields=['sex'])
            html = template.render(Context({'pk': self.worker.pk}))
            self.assertIn(f'title="{full}">{full}</span>', html)
            self.assertIn(f'title="{full}">{short}</span>', html)
        self.shift(1)
        person = first_watches()[self.worker.pk]
        self.assertEqual(person.label(self.today - timedelta(days=2)), 'Вновь принята')
        self.assertEqual(person.label(self.today), FIRST)

    def test_first_shift_without_bed_starts_30_calendar_days_only_once(self):
        self.shift(29)
        self.shift(3)
        info = first_watches()[self.worker.pk]
        self.assertEqual(info.label(self.today - timedelta(days=30)), NEW)
        self.assertEqual(info.label(self.today - timedelta(days=29)), FIRST)
        self.assertEqual(info.label(self.today), FIRST)
        self.assertEqual(info.label(self.today + timedelta(days=1)), '')

    def test_known_end_inclusive_and_second_watch_does_not_restart_badge(self):
        period = WatchPeriod.objects.create(
            name='Первая', starts_on=self.today - timedelta(days=45), ends_on=self.today - timedelta(days=5),
        )
        self.shift(40, period)
        self.shift(1)
        info = first_watches()[self.worker.pk]
        self.assertEqual(info.label(period.ends_on), FIRST)
        self.assertEqual(info.label(period.ends_on + timedelta(days=1)), '')
        self.assertEqual(info.label(self.today), '')

    def test_activation_of_a_plan_is_not_a_checkin(self):
        role = Role.objects.get_or_create(code='settlement_clerk', defaults={'name': 'Делопроизводитель'})[0]
        access = EmployeeAccess.objects.create(employee=self.worker, role=role, access_code='123456')
        board = HousingPreparation.objects.create(
            created_by=access, incoming_watch_seat='b', outgoing_watch_seat='a',
            arrival_from=self.today - timedelta(days=10),
            arrival_until=self.today - timedelta(days=9), beds={'A1': {'employee': self.worker.pk}},
        )
        self.assertEqual(newcomer_labels()[self.worker.pk], NEW)
        board.state = 'active'
        board.activated_at = self.now - timedelta(days=10)
        board.save()
        self.assertEqual(newcomer_labels()[self.worker.pk], NEW)

    def test_template_one_batch_for_many_rows_and_compact_label(self):
        self.shift(1)
        template = Template('{% load newcomers %}{% for p in people %}{% newcomer p.pk compact=True %}{% endfor %}')
        with self.assertNumQueries(3):
            html = template.render(Context({'people': [self.worker] * 100}))
        self.assertEqual(html.count('1-я вахта'), 100)

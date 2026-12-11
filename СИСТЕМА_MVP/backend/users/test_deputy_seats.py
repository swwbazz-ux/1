from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from importlib import import_module
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from .deputy_seats import change_employee_seat, employee_seat, seat_holder, seat_label, seat_revision, seat_rows, seat_scope
from .models import DeputySeat, Employee, EmployeeAccess, PersonnelPosition


class DeputySeatTests(TestCase):
    def setUp(self):
        self.first = self.person('Первый')
        self.second = self.person('Второй')

    def person(self, number, **fields):
        return Employee.objects.create(full_name=f'Тестовый {number}', personnel_number=number,
                                       status=Employee.Status.ACTIVE, **fields)

    def assign(self, employee, seat, **kwargs):
        return change_employee_seat(employee_id=employee.pk, seat=seat,
                                    expected_revision=seat_revision(seat_rows()), **kwargs)

    def test_move_replace_release_preserves_hr_record_and_access(self):
        position = PersonnelPosition.objects.create(code='qa-deputy-source', name='Должность заместителя из 1С')
        self.first.personnel_position = position
        self.first.save(update_fields=['personnel_position'])
        self.assertEqual((seat_scope('a'), seat_scope('b'), seat_scope('')), (('1', '2'), ('3', '4'), ()))
        self.assertEqual((seat_label('a'), seat_label('b')), ('Зам. нач. участка №1', 'Зам. нач. участка №2'))
        self.assign(self.first, 'a')
        self.assign(self.second, 'b')
        stale = seat_revision(seat_rows())
        self.assign(self.second, 'a')
        self.assertEqual(employee_seat(self.first), '')
        self.assertEqual(employee_seat(self.second), 'a')
        self.assertIsNone(seat_holder('b'))
        self.assertEqual(seat_holder('a'), self.second)
        with self.assertRaisesMessage(ValidationError, 'Обновите карточку'):
            change_employee_seat(employee_id=self.first.pk, seat='a', expected_revision=stale)
        self.first.refresh_from_db()
        self.assertEqual(self.first.personnel_position, position)
        self.assertFalse(EmployeeAccess.objects.exists())
        self.assign(self.second, '')
        self.assertIsNone(seat_holder('a'))
        revision = seat_revision(seat_rows())
        self.assign(self.second, '')
        self.assertEqual(seat_revision(seat_rows()), revision)

    def test_machine_and_inactive_people_and_protected_replacements(self):
        owner = self.person('Владелец', is_protected=True)
        with self.assertRaises(ValidationError):
            self.assign(owner, 'b')
        self.assign(owner, 'b', actor_id=owner.pk)
        with self.assertRaises(ValidationError):
            self.assign(self.first, 'b', actor_id=self.first.pk)
        self.assertEqual(seat_holder('b'), owner)
        for employee in (self.person('@excavator:431'), self.person('Уволен', is_active=False),
                         self.person('Будущий', hired_at=timezone.localdate() + timedelta(days=1))):
            with self.subTest(employee=employee.pk), self.assertRaises(ValidationError):
                self.assign(employee, 'a')
        self.assertIsNone(seat_holder('a'))

    def test_dismissal_and_bulk_deactivation_vacate_assignment_before_rehire(self):
        self.assign(self.first, 'a')
        self.assign(self.second, 'b')
        previous = seat_revision(seat_rows())
        self.first.status = Employee.Status.DISMISSED
        self.first.save(update_fields=['status'])
        Employee.objects.filter(pk=self.second.pk).update(is_active=False)
        self.assertIsNone(seat_holder('a'))
        self.assertIsNone(seat_holder('b'))
        self.assertEqual(employee_seat(self.second), '')
        self.assertFalse(DeputySeat.objects.exclude(employee=None).exists())
        Employee.objects.filter(pk__in=[self.first.pk, self.second.pk]).update(status=Employee.Status.ACTIVE, is_active=True)
        self.assertEqual(employee_seat(self.first), '')
        with self.assertRaises(ValidationError):
            change_employee_seat(employee_id=self.second.pk, seat='a', expected_revision=previous)

    def test_schema_prevents_double_assignment_and_unknown_seats(self):
        self.assign(self.first, 'a')
        with self.assertRaises(IntegrityError), transaction.atomic():
            DeputySeat.objects.filter(pk='b').update(employee=self.first)
        with self.assertRaises(IntegrityError), transaction.atomic():
            DeputySeat.objects.create(code='x')

    def test_historical_seed_is_exact_unambiguous_and_keeps_later_decisions(self):
        migration = import_module('users.migrations.0032_deputy_seats')
        editor = SimpleNamespace(connection=connection)
        identities = {
            sha256(f'{p.personnel_number}|{p.full_name.casefold()}'.encode()).hexdigest(): code
            for p, code in ((self.first, 'a'), (self.second, 'b'))
        }
        duplicate = self.person('Дубликат')
        duplicate.personnel_number = f' {self.second.personnel_number} '
        duplicate.save(update_fields=['personnel_number'])
        with patch.dict(migration.INITIAL_SEATS, identities, clear=True):
            migration.seed_seats(apps, editor)
            self.assertEqual(seat_holder('a'), self.first)
            self.assertIsNone(seat_holder('b'))
            duplicate.is_active = False
            duplicate.save(update_fields=['is_active'])
            migration.seed_seats(apps, editor)
            self.assertEqual(seat_holder('b'), self.second)
            before = seat_revision(seat_rows())
            migration.seed_seats(apps, editor)
            self.assertEqual(seat_revision(seat_rows()), before)
            self.assign(self.first, '')
            successor = self.person('Преемник')
            self.assign(successor, 'b')
            migration.seed_seats(apps, editor)
            self.assertIsNone(seat_holder('a'))
            self.assertEqual(seat_holder('b'), successor)
        self.assertFalse(EmployeeAccess.objects.exists())


@skipUnlessDBFeature('has_select_for_update')
class DeputySeatConcurrencyTests(TransactionTestCase):
    def test_racing_replacements_from_same_revision_only_accept_one(self):
        for code in ('a', 'b'):
            DeputySeat.objects.get_or_create(code=code)
        candidates = [Employee.objects.create(full_name=f'Кандидат {n}', status=Employee.Status.ACTIVE)
                      for n in (1, 2)]
        revision = seat_revision(seat_rows())
        barrier = Barrier(2)

        def claim(pk):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                change_employee_seat(employee_id=pk, seat='a', expected_revision=revision)
                return 'assigned'
            except ValidationError as error:
                return error.code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, [employee.pk for employee in candidates]))
        self.assertCountEqual(results, ['assigned', 'stale_deputy_seat'])
        self.assertIn(seat_holder('a'), candidates)

from datetime import date, timedelta
from tempfile import TemporaryDirectory

from django.test import TestCase
from django.utils import timezone

from rotations.models import RotationCollectionCycle, RotationResponse, WatchExtensionCase
from shifts.models import WatchPeriod
from users.models import Employee, EmployeeAccess, Role

from .current_housing_draft import CurrentHousingDraft
from .models import HousingPreparation
from .preparation_extensions import preparation_extension_storage
from .turnover_extensions import protected_employee_ids


class TurnoverExtensionTests(TestCase):
    change = date(2026, 12, 14)

    @classmethod
    def setUpTestData(cls):
        cls.people = [
            Employee.objects.create(
                full_name=f'Тестов{index} Сергей Петрович', personnel_number=f'8740{index}',
                status=Employee.Status.ACTIVE,
            ) for index in range(8)
        ]
        cls.ids = [person.pk for person in cls.people]
        cls.access = EmployeeAccess.objects.create(
            employee=cls.people[0], role=Role.objects.create(code='qa-turnover', name='Проверка перевахтовки'),
            access_code='qa-turnover',
        )

    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(PORTAL_PRIVATE_MEDIA_ROOT=root))

    def board(self, day, *, state=HousingPreparation.State.ARCHIVED, decisions=None):
        return HousingPreparation.objects.create(
            incoming_watch_seat='b', outgoing_watch_seat='a', state=state,
            arrival_from=day - timedelta(days=1), arrival_until=day,
            created_by=self.access, arrival_decisions=decisions or {},
        )

    def row(self, index, **extra):
        person = self.people[index]
        return dict({'name': person.full_name, 'number': person.personnel_number, 'approval': 'согласован',
                     'start': '', 'end': ''}, **extra)

    def roster(self, board, rows, **extra):
        storage = preparation_extension_storage(board)
        with storage.locked():
            storage.save(CurrentHousingDraft.from_workbook('', b'', board.arrival_from).with_review(
                {'extensions': rows, **extra}
            ))

    def test_closed_stay_uses_its_own_archived_roster_and_inclusive_dates(self):
        self.roster(self.board(self.change), [
            self.row(0, end='2026-12-14'),
            self.row(1, start='2026-12-15', end='2026-12-25'),
            self.row(2, approval='ожидается решение'),
            self.row(3, start='2026-12-16', end='2026-12-25'),
            self.row(4, end='2026-12-13'),
            self.row(5, end='2026-12-13', manual_end={'employee': self.ids[5], 'date': '2026-12-20'}),
        ])
        self.roster(self.board(date(2026, 11, 14)), [self.row(6)])
        self.roster(self.board(date(2027, 1, 14), state=HousingPreparation.State.ACTIVE), [self.row(7)])
        with self.assertNumQueries(3):
            self.assertEqual(protected_employee_ids(iter(self.ids), self.change),
                             {self.ids[i] for i in (0, 1, 2, 5)})
        self.assertEqual(protected_employee_ids(self.ids[3:5], self.change), set())

    def test_operator_decisions_and_bound_employee_take_precedence(self):
        decisions = {str(self.ids[3]): {'coming': False, 'housing_reason': 'extension_cancelled'}}
        board = self.board(self.change, state=HousingPreparation.State.DRAFT, decisions=decisions)
        self.roster(board, [
            self.row(0), self.row(1, ignored=True), self.row(2, approval='отказ'), self.row(3),
            self.row(4, linked_employee=self.ids[5]),
            self.row(6, override={'employee': self.ids[6], 'approval': 'отказ'}),
        ], removed_rows={'0': {}})
        self.assertEqual(protected_employee_ids(self.ids, self.change), {self.ids[5]})

    def test_rotation_decisions_cover_the_next_day_without_a_board(self):
        watch = WatchPeriod.objects.create(
            name='Проверка продления', starts_on=date(2026, 11, 15), ends_on=self.change,
        )
        cycle = RotationCollectionCycle.objects.create(
            name='Проверка продления', target_watch_period=watch, response_deadline=timezone.now(),
        )
        states = WatchExtensionCase.DecisionStatus
        for index, (status, start, end) in enumerate((
            (states.APPROVED, 14, 14), (states.APPROVED, 15, 21), (states.PENDING, 15, 25),
            (states.REJECTED, 14, 21), (states.APPROVED, 10, 13), (states.APPROVED, 16, 25),
        )):
            person = self.people[index]
            reply = RotationResponse.objects.create(cycle=cycle, employee=person, snapshot_full_name=person.full_name)
            WatchExtensionCase.objects.create(
                response=reply, decision_status=status, extension_start=self.change.replace(day=start),
                extension_end=self.change.replace(day=end),
                decision_at=None if status == states.PENDING else timezone.now(),
                decision_by=None if status == states.PENDING else self.people[7],
            )
        self.assertEqual(protected_employee_ids(self.ids, self.change), set(self.ids[:3]))

    def test_unmatched_roster_blocks_only_possible_matches(self):
        self.roster(self.board(self.change), [
            self.row(0, name='Возможна опечатка'),
            self.row(1, number='unknown'),
        ])
        self.assertEqual(protected_employee_ids(self.ids, self.change), set(self.ids[:2]))

    def test_invalid_store_disables_automatic_transfer(self):
        with self.assertNumQueries(0):
            self.assertEqual(protected_employee_ids([], self.change), set())
        storage = preparation_extension_storage(self.board(self.change))
        with storage.locked():
            storage.path.write_text('{', encoding='utf-8')
        self.assertEqual(protected_employee_ids(self.ids, self.change), set(self.ids))

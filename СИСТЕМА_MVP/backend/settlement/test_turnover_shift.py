from datetime import date, datetime, timedelta

from django.test import TestCase

from assignments.models import (
    AssignmentStatus, CrewOffEquipment, CrewPlan, CrewPlanSlot, CrewPlanStatus,
    EquipmentAssignment, OffEquipmentStatus,
)
from assignments.services import _bulk_create_published_plan_assignments
from core.production_time import BUSINESS_TIME_ZONE
from references.models import Equipment, EquipmentType
from shifts.models import EmployeeShift
from users.models import Employee, Role

from .turnover_shift import turnover_shifts


class TurnoverShiftTests(TestCase):
    day = date(2026, 12, 13)

    @classmethod
    def setUpTestData(cls):
        cls.primary, cls.other, cls.third = [
            Employee.objects.create(full_name=f'Работник {i}') for i in range(3)
        ]
        cls.role = Role.objects.create(code='turnover_driver', name='Проверка перевахтовки')
        cls.truck = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Проверка расстановки'),
            garage_number='QA-13',
        )

    def slot(self, shift, *, offset=0, status=CrewPlanStatus.PUBLISHED, revision=1, **people):
        plan = CrewPlan.objects.create(
            work_date=self.day + timedelta(days=offset), role=self.role, status=status, revision=revision,
        )
        return CrewPlanSlot.objects.create(plan=plan, equipment=self.truck, shift_type=shift, **people)

    def test_batch_uses_only_last_published_revision_and_includes_second_crew_member(self):
        self.slot('night', employee=self.primary, status=CrewPlanStatus.SUPERSEDED)
        slot = self.slot('day', employee=self.primary, secondary_employee=self.other, revision=2)
        CrewPlanSlot.objects.create(plan=slot.plan, equipment=self.truck, reported_employee=self.third,
                                    shift_type='night')
        self.slot('night', employee=self.primary, status=CrewPlanStatus.DRAFT, revision=3)
        self.slot('night', employee=self.primary, offset=1)
        with self.assertNumQueries(4):
            self.assertEqual(turnover_shifts([self.primary.pk, self.other.pk, self.third.pk], self.day),
                             {self.primary.pk: 'day', self.other.pk: 'day', self.third.pk: 'night'})
        self.assertEqual(turnover_shifts([self.other.pk], self.day), {self.other.pk: 'day'})
        with self.assertNumQueries(0):
            self.assertEqual(turnover_shifts([None], self.day), {})

    def test_closed_night_shift_after_midnight_is_owned_by_previous_work_date(self):
        EmployeeShift.objects.create(
            employee=self.primary, shift_type='night',
            opened_at=datetime(2026, 12, 14, 0, 20, tzinfo=BUSINESS_TIME_ZONE),
            closed_at=datetime(2026, 12, 14, 8, 0, tzinfo=BUSINESS_TIME_ZONE),
        )
        self.assertEqual(turnover_shifts([self.primary.pk], self.day), {self.primary.pk: 'night'})
        self.assertEqual(turnover_shifts([self.primary.pk], self.day + timedelta(days=1)), {})
        self.slot('day', employee=self.primary)
        self.assertEqual(turnover_shifts([self.primary.pk], self.day), {})

    def test_prior_official_assignment_must_still_cover_shift_and_have_no_replacement_plan(self):
        slot = self.slot('night', offset=-1, employee=self.primary)
        accepted = datetime(2026, 12, 12, 17, tzinfo=BUSINESS_TIME_ZONE)
        assignment, = _bulk_create_published_plan_assignments([EquipmentAssignment(
            employee=self.primary, role=self.role, equipment=self.truck, shift_type='night',
            status=AssignmentStatus.ACCEPTED, accepted_at=accepted,
            ended_at=datetime(2026, 12, 14, 9, tzinfo=BUSINESS_TIME_ZONE),
            source_kind=EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN, source_crew_plan_slot=slot,
        )])
        self.assertEqual(turnover_shifts([self.primary.pk], self.day), {self.primary.pk: 'night'})
        self.assertEqual(turnover_shifts([self.primary.pk], self.day + timedelta(days=1)), {})
        self.slot('night', employee=self.other)
        self.assertEqual(turnover_shifts([assignment.employee_id], self.day), {})

    def test_off_equipment_needs_explicit_work_and_a_shift_on_the_right_day(self):
        CrewOffEquipment.objects.create(
            work_date=self.day, employee=self.primary, status=OffEquipmentStatus.OTHER_WORK, shift_type='night',
        )
        CrewOffEquipment.objects.create(
            work_date=self.day, employee=self.other, status=OffEquipmentStatus.RESERVE,
        )
        CrewOffEquipment.objects.create(
            work_date=self.day, employee=self.third, status=OffEquipmentStatus.SUSPENDED,
        )
        self.slot('day', employee=self.third)
        ids = [self.primary.pk, self.other.pk, self.third.pk]
        self.assertEqual(turnover_shifts(ids, self.day), {self.primary.pk: 'night'})
        self.assertEqual(turnover_shifts(ids, self.day + timedelta(days=1)), {})

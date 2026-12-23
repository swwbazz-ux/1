"""Confirm one reviewed night seat. No publication, shift edits or access changes."""
import argparse
import os
import sys
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path

DAY = date(2026, 12, 24)
SOURCE = 21520
EXPECTED = '6e31b0b2540e5821b5c5d0d4e60e78b01c48887e09f79bfdad69daf623c8f349'


def check(ok, message):
    if not ok:
        raise ValueError(message)


def confirm(apply):
    from django.db import transaction
    from django.db.models import Q
    from django.utils import timezone
    from assignments import services as service
    from assignments.crew_permissions import PlacementWatches
    from assignments.models import CrewPlan, CrewPlanSlot, CrewOffEquipment, EquipmentAssignment
    from shifts.models import EmployeeShift
    from users.models import Employee, AdminActionLog
    from references.models import Equipment

    def lock(q):
        return q.select_for_update(of=('self',)) if apply else q

    with transaction.atomic():
        w = PlacementWatches.load(lock=apply)
        check(service.production_work_date() == DAY and w.current_seat == 'b' and not w.awaiting_swap
              and w.receipt and w.receipt.pk == 4618, 'Watch changed')
        s = lock(CrewPlanSlot.objects.all()).get(
            pk=SOURCE, plan__work_date=DAY-timedelta(days=1), plan__status='draft',
            plan__housing_preparation=None, plan__role__code='driver', shift_type='night')
        e = lock(Employee.objects.all()).get(pk=s.employee_id, is_active=True, status='active')
        m = lock(Equipment.objects.all()).get(pk=s.equipment_id, is_active=True)
        role = s.plan.role
        key = (s.pk, e.pk, e.full_name, m.pk, m.garage_number, s.shift_type)
        check(sha256(str(key).encode()).hexdigest() == EXPECTED and s.baseline_reported_employee_id == e.pk,
              'Source changed')
        day = CrewPlan.objects.filter(role=role, work_date=DAY, housing_preparation=None)
        check(not day.exists(), 'Today already opened')
        plan = CrewPlan(role=role, work_date=DAY)
        def seats():
            return {(r.equipment_id, r.shift_type): (r.employee_id, r.reported_employee_id, r.secondary_employee_id)
                    for r in service.crew_export_slots(plan, [])}
        before = seats()
        target = (m.pk, s.shift_type)
        check(before.get(target) == (None, e.pk, None), 'Seat changed')
        scope = Q(employee=e) | Q(equipment=m)
        check(not EmployeeShift.objects.filter(scope, closed_at=None).exists(), 'Shift open')
        check(not CrewOffEquipment.objects.filter(employee=e, work_date=DAY).exists(), 'Off equipment')
        live = EquipmentAssignment.objects.filter(scope, ended_at=None)
        check(not live.filter(planned_ends_at__lte=timezone.now()+timedelta(minutes=5)).exists(), 'Expiring')
        check(not live.filter(Q(employee=e) | Q(shift_type=s.shift_type),
                              status__in=['pending', 'accepted']).exists(), 'Conflict')
        service.validate_work_assignment(employee=e, role=role, equipment=m, shift_type=s.shift_type)
        service.validate_other_crew_bookings(plan, [e.pk], equipment_id=m.pk)
        if not apply:
            return 'reviewed=1 changed=0'
        assignment, created = service.set_active_equipment_assignment(
            employee=e, role=role, equipment=m, shift_type=s.shift_type)
        check(created and service.get_field_assignment(e, 'driver').pk == assignment.pk and
              service.work_assignment_state(e, assignment) == 'assigned', 'App mismatch')
        before[target] = (e.pk, None, None)
        check(seats() == before and not day.exists(), 'Other seats changed')
        AdminActionLog.objects.create(
            action='Подтверждено одно ночное назначение по решению владельца',
            action_code='confirm_driver_seat_20261224', object_type='EquipmentAssignment',
            object_id=str(assignment.pk), object_repr=e.full_name, old_value='Фактическое место',
            new_value=str(m.garage_number) + ' · ночь')
        return 'reviewed=1 changed=1 other_seats_changed=0'


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django
    django.setup()
    print(confirm(args.apply))

"""One-time driver access issuance for a reviewed roster."""
import argparse
import os
import sys
from datetime import date
from hashlib import sha256
from pathlib import Path

ROSTER = '9863f7e2a98d97068606f6f53ef892b4cc9abaaf55b8e77c6f05fc6e81dbd75c'
DAY = date(2026, 12, 24)


def check(condition):
    if not condition:
        raise ValueError('Driver access precondition changed')


def prepare(apply):
    from django.db import transaction
    from assignments.crew_permissions import PlacementWatches
    from assignments.models import CrewPlanSlot, EquipmentAssignment
    from assignments.services import get_field_assignment, production_work_date
    from users.models import AdminActionLog, Employee, EmployeeAccess, Role
    from users.oup_services import issue_employee_access
    from users.work_profiles import (
        app_role_matches_profile, legacy_work_category_for_specialization, validate_base_specialization,
    )
    from shifts.models import EmployeeShift

    def snapshot():
        return (
            list(CrewPlanSlot.objects.filter(plan__work_date__gte=DAY).order_by('pk').values()),
            list(EquipmentAssignment.objects.filter(ended_at=None).order_by('pk').values()),
            list(EmployeeShift.objects.filter(closed_at=None).order_by('pk').values()),
        )

    def lock(q):
        return q.select_for_update(of=('self',)) if apply else q

    with transaction.atomic():
        watch = PlacementWatches.load(lock=apply)
        check(production_work_date() == DAY and watch.current_seat == 'b' and not watch.awaiting_swap
              and watch.receipt and watch.receipt.pk == 4618)
        role = Role.objects.get(code='driver', is_active=True)
        profiles = Employee._meta.get_field('base_specialization').related_model
        spec = profiles.objects.get(code='haul_truck_driver', is_active=True, access_role=role)
        ids = [581, 583, 584, 586, 595, 597, 662]
        people = list(lock(Employee.objects.filter(pk__in=ids, is_active=True, status='active',
                                                  is_protected=False)).order_by('pk'))
        check(len(people) == 7 and not EmployeeAccess.objects.filter(employee_id__in=ids).exists())
        check(not EmployeeShift.objects.filter(employee_id__in=ids, closed_at=None).exists())
        rows = []
        changed = []
        for e in people:
            a = get_field_assignment(e, 'driver')
            check(a and a.employee_id == e.pk and a.role_id == role.pk)
            rows.append((e.pk, e.full_name, e.personnel_number, e.personnel_position_id, a.equipment_id, a.shift_type))
            validate_base_specialization(personnel_position=e.personnel_position, specialization=spec)
            if not e.base_specialization_id:
                check(e.work_category == 'other')
                e.base_specialization = spec
                e.work_category = legacy_work_category_for_specialization(spec)
                changed.append(e)
            check(e.base_specialization_id == spec.pk and e.work_category == 'driver')
            check(app_role_matches_profile(e, 'driver', allow_pending_access=True))
        check(len(changed) == 6 and sha256(str(rows).encode()).hexdigest() == ROSTER)
        if not apply:
            return 'reviewed=7 writes=0'
        before = snapshot()
        for e in changed:
            e.save(update_fields=['base_specialization', 'work_category'])
            AdminActionLog.objects.create(
                action='Установлена специализация по решению владельца',
                action_code='driver_profile_20261224', object_type='Employee', object_id=str(e.pk),
                object_repr=e.full_name, old_value='Не указана', new_value=spec.name,
            )
        for e in people:
            access, _, created = issue_employee_access(employee=e, role=role, actor=None)
            check(created and access.is_active and access.status == 'not_activated')
        check(EmployeeAccess.objects.filter(employee_id__in=ids, role=role, is_active=True,
                                            status='not_activated', activated_at=None).count() == 7)
        check(snapshot() == before)
        return 'profiles=6 issued=7 placement_and_shifts_unchanged=1'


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
    print(prepare(args.apply))

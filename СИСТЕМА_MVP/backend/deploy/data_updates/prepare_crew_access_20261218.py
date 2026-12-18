#!/usr/bin/env python3
"""Prepare pending personal logins for the approved published crew only."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

TARGET = '66d822251ba77790693ba7ec000bc10f1c08a3f409c75911746db5a238849dce'
PLANS = {'driver': 409, 'excavator_operator': 401}
SEATS = {'driver': {'10', '13', '19', '26', '39', '41'}, 'excavator_operator': {'1', '7', '8'}}


def fingerprint(rows):
    return sha256('\n'.join(sorted(rows)).encode()).hexdigest()


def prepare(apply):
    from django.db import transaction
    from assignments.models import CrewPlan, CrewPlanSlot, EquipmentAssignment
    from assignments.services import get_field_assignment, published_pairs, production_work_date
    from shifts.models import EmployeeShift
    from users.models import AdminActionLog, Employee, EmployeeAccess
    from users.work_profiles import app_role_matches_profile

    def snapshot():
        return (
            list(CrewPlanSlot.objects.filter(plan_id__in=PLANS.values()).order_by('pk').values()),
            list(EquipmentAssignment.objects.filter(ended_at=None).order_by('pk').values()),
            list(EmployeeShift.objects.filter(closed_at=None).order_by('pk').values()),
        )

    with transaction.atomic():
        plans = list(CrewPlan.objects.select_for_update().filter(
            pk__in=PLANS.values(), status='published', work_date=production_work_date(),
            role__is_active=True,
        ).order_by('pk'))
        if len(plans) != 2:
            raise ValueError('Publication changed')
        slots = []
        for code, pk in PLANS.items():
            slots.extend(s for s in published_pairs(code).filter(plan_id=pk).select_related(
                'equipment', 'plan__role',
            ) if s.equipment.garage_number in SEATS[code] and
                s.shift_type == ('night' if code == 'excavator_operator' and s.equipment.garage_number == '8' else 'day'))
        people = Employee.objects.select_for_update().filter(
            pk__in=[s.secondary_employee_id for s in slots], is_active=True, status=Employee.Status.ACTIVE,
            is_protected=False,
        ).order_by('pk').in_bulk()
        if len(people) != 9 or len(slots) != 9:
            raise ValueError('Crew size changed')
        rows, missing = [], []
        for slot in slots:
            employee = people[slot.secondary_employee_id]
            role = slot.plan.role
            name = ' '.join(employee.full_name.split()).casefold()
            rows.append('|'.join([role.code, slot.equipment.garage_number, slot.shift_type, name]))
            for person in (employee, slot.employee):
                assignment = get_field_assignment(person, role.code)
                if getattr(assignment, 'crew_slot_id', None) != slot.pk or not assignment.equipment.is_active:
                    raise ValueError('Assignment mismatch')
            if not employee.phone or not app_role_matches_profile(employee, role.code, allow_pending_access=True):
                raise ValueError('Profile changed')
            access = list(employee.accesses.select_for_update().filter(role=role))
            if not access:
                missing.append((employee, role))
            elif len(access) != 1 or not access[0].is_active or access[0].status not in ('not_activated', 'activated'):
                raise ValueError('Access requires review')
        if fingerprint(rows) != TARGET:
            raise ValueError('Crew fingerprint mismatch')
        before = snapshot()
        if apply:
            for person, role in missing:
                access = EmployeeAccess.objects.create(employee=person, role=role, access_code='',
                                                       status=EmployeeAccess.Status.NOT_ACTIVATED, is_active=True)
                AdminActionLog.objects.create(
                    action='Подготовлен личный доступ напарника', action_code='crew_partner_access_prepared',
                    object_type='EmployeeAccess', object_id=str(access.pk), object_repr=person.full_name,
                    new_value=role.name, comment='prepare_crew_access_20261218',
                )
            for person, role in missing:
                if not EmployeeAccess.objects.filter(employee=person, role=role, is_active=True,
                        access_code='', status='not_activated', activated_at=None).exists():
                    raise ValueError('Pending access check failed')
        if snapshot() != before:
            raise ValueError('Placement or open shifts changed')
        return dict(operation='crew_access_20261218', checked=len(rows), missing=len(missing),
                    created=len(missing) if apply else 0, applied=apply, unchanged=True)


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
    print(json.dumps(prepare(args.apply), sort_keys=True))

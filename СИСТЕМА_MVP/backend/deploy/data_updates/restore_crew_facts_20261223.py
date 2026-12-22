"""Restore three reviewed factual seats in the 23 December draft only."""

import argparse
import json
import os
import sys
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path


DAY = date(2026, 12, 23)
# Verify the reviewed source rows without exporting employee data.
EXPECTED = '06bfb1a963029ddaf135253e24c92011e327c72889bc6037b577dba63f9b55bd'
# Role, source slot, target slot (the last category has no draft yet).
SEATS = (
    ('driver', 21296, 21520),
    ('excavator_operator', 21177, 21583),
    ('crew_kdm', 20881, None),
)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def restore(*, apply):
    from django.db import transaction
    from assignments.crew_permissions import PlacementWatches
    from assignments.models import CrewPlan, CrewPlanSlot, EquipmentAssignment
    from assignments.off_equipment import validate_off_equipment_assignment
    from assignments.services import (
        crew_export_slots, get_or_create_crew_draft, production_work_date,
        validate_employee_equipment_organization, validate_other_crew_bookings,
    )
    from users.models import Employee

    def lock(query):
        return query.select_for_update(of=('self',)) if apply else query

    def snapshot(plan):
        rows = list(plan.slots.all()) if plan.pk else []
        return {(s.equipment_id, s.shift_type): (
            s.employee_id, s.reported_employee_id, s.secondary_employee_id,
            s.baseline_employee_id, s.baseline_reported_employee_id, s.baseline_secondary_employee_id,
        ) for s in crew_export_slots(plan, rows)}

    with transaction.atomic():
        watch = PlacementWatches.load(lock=apply)
        check(production_work_date() == DAY and watch.current_seat == 'b' and not watch.awaiting_swap
              and watch.active and watch.active.pk == 1 and watch.receipt, 'Unexpected watch or date')
        sources = []
        for code, source_id, target_id in SEATS:
            source = lock(CrewPlanSlot.objects.all()).get(
                pk=source_id, plan__role__code=code, plan__work_date=DAY - timedelta(days=1),
                plan__housing_preparation=None, plan__status='draft' if code == 'crew_kdm' else 'published',
                plan__created_at__gt=watch.receipt.created_at, employee=None, reported_employee__isnull=False,
            )
            sources.append((source, target_id))
        fingerprint = [(s.pk, s.equipment_id, s.equipment.garage_number, s.shift_type,
                        s.reported_employee_id, s.secondary_employee_id) for s, _ in sources]
        check(sha256(str(fingerprint).encode()).hexdigest() == EXPECTED, 'Previous seats changed')
        ids = {s.reported_employee_id for s, _ in sources}
        people = lock(Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE)).in_bulk(ids)
        check(set(people) == ids and len(ids) == 3, 'Unexpected personnel')
        validate_off_equipment_assignment(DAY, ids)
        live = EquipmentAssignment.objects.filter(ended_at=None, status__in=('accepted', 'pending'))
        check(not live.filter(employee_id__in=ids).exists(), 'A live assignment exists')
        pending = []
        for source, target_id in sources:
            role = source.plan.role
            machine, shift = source.equipment_id, source.shift_type
            person, partner = source.reported_employee_id, source.secondary_employee_id
            validate_employee_equipment_organization(people[person], source.equipment)
            check(not live.filter(equipment_id=machine, shift_type=shift, shift=None).exists(),
                  'The place has a live assignment')
            plans = list(lock(CrewPlan.objects.filter(role=role, work_date=DAY, housing_preparation=None)))
            check(not plans or len(plans) == 1 and plans[0].status == 'draft' and plans[0].revision == 1,
                  'Unexpected publication or revision')
            plan = plans[0] if plans else CrewPlan(role=role, work_date=DAY)
            if plan.pk:
                list(lock(plan.slots.all()).order_by('pk').values_list('pk', flat=True))
            validate_other_crew_bookings(plan, [person])
            before = snapshot(plan)
            key = (machine, shift)
            if target_id:
                check(plan.pk and plan.slots.filter(pk=target_id, equipment_id=machine, shift_type=shift).exists(),
                      'Draft slot changed')
            restored = (None, person, partner, None, person, partner)
            if before.get(key) == restored:
                continue
            check((not plan.pk or plan.version == 1) and before.get(key) == (None, None, partner, None, None, partner),
                  'The target was edited')
            check(not any(ids.intersection(row[:3]) for row in before.values()), 'Person already seated')
            pending.append((plan, key, person, {**before, key: restored}))

        check(len(pending) in (0, 3), 'Partial change since review')
        if apply:
            for plan, (machine, shift), person, expected in pending:
                if not plan.pk:
                    # No KDM draft yet. Materialize its normal projection; verify every other seat below.
                    plan, created = get_or_create_crew_draft(role=plan.role, work_date=DAY)
                    check(created, 'A draft appeared concurrently')
                count = plan.slots.filter(
                    equipment_id=machine, shift_type=shift, employee=None, reported_employee=None,
                    baseline_employee=None, baseline_reported_employee=None,
                ).update(reported_employee_id=person, baseline_reported_employee_id=person)
                check(count == 1, 'Unexpected number of updated seats')
                plan.version += 1
                plan.save(update_fields=['version', 'updated_at'])
                check(snapshot(plan) == expected, 'Unexpected crew change')
        return {'planned': len(pending), 'restored': len(pending) if apply else 0}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django
    django.setup()
    print(json.dumps(restore(apply=args.apply), sort_keys=True))

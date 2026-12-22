#!/usr/bin/env python3
"""Register the tractor category only. No draft opening, publishing or crew writes."""
import argparse
import os
import sys
from pathlib import Path
from types import SimpleNamespace


def register(*, apply):
    from django.core.management import call_command
    from django.db import connection, transaction

    from assignments.crew_categories import crew_equipment_number
    from assignments.deputy_views import (
        CREW_REPAIR_SUFFIX, _crew_category_navigation, _crew_export_rows, build_deputy_crew_plan_workbook,
    )
    from assignments.models import CrewPlan, CrewPlanSlot, CrewPlanStatus
    from assignments.services import equipment_queryset_for_work_role, production_work_date
    from core.models import OperationalStateEvent, OperationalStateVersion
    from users.models import PersonnelPosition, ProductionSpecialization, Role

    # Role creation also signals a catalogue refresh to connected screens.
    links = PersonnelPosition.allowed_specializations.through
    allowed = (Role, ProductionSpecialization, links, OperationalStateVersion, OperationalStateEvent)
    writes = tuple(f'INSERT INTO "{model._meta.db_table}" ' for model in allowed)
    writes += (f'UPDATE "{OperationalStateVersion._meta.db_table}" SET ',)
    if connection.vendor == 'sqlite':
        writes += (f'INSERT OR IGNORE INTO "{links._meta.db_table}" ',)

    def catalogue_only(execute, sql, params, many, context):
        statement = sql.lstrip()
        if not statement.startswith(('SELECT ', 'SAVEPOINT ', 'RELEASE SAVEPOINT ', 'ROLLBACK TO SAVEPOINT ')):
            if not apply or not statement.startswith(writes):
                raise RuntimeError('Unexpected write outside the tractor catalogue')
        return execute(sql, params, many, context)

    with transaction.atomic(), connection.execute_wrapper(catalogue_only):
        today = production_work_date()
        machines = [item for item in equipment_queryset_for_work_role('crew_tractor')
                    if crew_equipment_number(item).lstrip('0') == '53']
        if len(machines) != 1 or not machines[0].is_own or machines[0].contractor_organization_id:
            raise RuntimeError('Expected one active own tractor 53 in the directory')
        machine = machines[0]
        if equipment_queryset_for_work_role('driver').filter(pk=machine.pk).exists():
            raise RuntimeError('Tractor also listed as a truck')
        previous = CrewPlanSlot.objects.filter(
            equipment=machine, plan__work_date=today, plan__role__code='driver',
            plan__status__in=(CrewPlanStatus.DRAFT, CrewPlanStatus.PUBLISHED),
        ).exclude(employee=None, secondary_employee=None, reported_employee=None).count()
        print(f'TRACTOR_CHECK own=1 truck=0 previous_occupied_slots={previous}')
        call_command('prepare_deputy_fleet', tractor_only=True, dry_run=not apply)
        if not apply:
            print('TRACTOR_DRY_RUN_OK')
            return
        if not any(tab['code'] == 'crew_tractor' and tab['label'] == 'Тягачи'
                   for tab in _crew_category_navigation(today)):
            raise RuntimeError('Tractor tab missing')
        role = Role.objects.get(code='crew_tractor', is_active=True)
        plan = CrewPlan.objects.filter(role=role, work_date=today, status=CrewPlanStatus.DRAFT).first()
        if plan is None:
            plan = CrewPlan(role=role, work_date=today, status=CrewPlanStatus.DRAFT)
        number = crew_equipment_number(machine)
        if sum(r['type'] == 'Тягач' and r['number'] == number for r in _crew_export_rows(plan)) != 1:
            raise RuntimeError('Tractor missing or duplicated in image data')
        for include in (False, True):
            book = build_deputy_crew_plan_workbook(plan, actor=SimpleNamespace(full_name='Проверка'),
                                                   include_contractors=include)
            rows = book.active.iter_rows(min_row=3, max_col=2, values_only=True)
            if sum(kind.removesuffix(CREW_REPAIR_SUFFIX) == 'Тягач' and n == number for kind, n in rows) != 1:
                raise RuntimeError('Tractor missing or duplicated in spreadsheet')
        print('TRACTOR_OK tab=1 own_excel=1 full_excel=1 max_rows=1 crew_writes=0')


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
    register(apply=args.apply)

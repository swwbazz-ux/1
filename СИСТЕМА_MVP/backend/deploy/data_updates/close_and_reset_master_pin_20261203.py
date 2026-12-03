#!/usr/bin/env python3
"""Close one approved master shift before reissuing its role PIN."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
SELECTOR_SALT = "copper.support.close_and_reset_master_pin.20261203.v1"
EXPECTED_EMPLOYEE = "191410a1e13612025b239e26e467d968b7ca5179273ea8b0e81dc306c9d03426"
EXPECTED_ACTOR = "7da3a1f7148563eb4993501d4543646f9769cbf7e773a85220bdab29e411c4fb"
EXPECTED_SHIFT = "ecf2be69795044a38003692f9af6f8e5c07daaad61faff6de96697b816bb1984"
EXPECTED_ACCESS = "f925b19a88c810f16805d9ec41297da7a36155b8208826e479b01d74792f760b"
ROLE = "mining_master"


def exactly_one(records, error):
    if len(records) != 1:
        raise SystemExit(error)
    return records[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    sys.path.insert(0, str(APP))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django

    django.setup()
    from django.db import connection, transaction
    from django.utils import timezone
    from django.utils.crypto import salted_hmac

    from shifts.models import EmployeeShift
    from users.models import Employee, EmployeeAccess
    from users.views import generate_unique_access_code, log_admin_action

    def token(kind, value):
        return salted_hmac(f"{SELECTOR_SALT}.{kind}", value, algorithm="sha256").hexdigest()

    if connection.vendor != "postgresql":
        raise SystemExit("Ожидается рабочая PostgreSQL.")
    if timezone.localdate() != date(2026, 12, 3):
        raise SystemExit("Истёк день, на который согласовано закрытие смены.")

    with transaction.atomic():
        with connection.cursor() as cursor:
            if args.dry_run:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SET LOCAL statement_timeout = '12s'")
            cursor.execute("SET LOCAL lock_timeout = '4s'")

        actor_accesses = EmployeeAccess.objects.filter(
            employee__is_protected=True, employee__is_active=True,
            role__code="admin", role__is_active=True,
            status=EmployeeAccess.Status.ACTIVATED, is_active=True,
        ).select_related("employee")
        actor_access = exactly_one(
            [
                access for access in actor_accesses
                if token("actor", f"{access.pk}:{access.employee_id}:"
                         f"{access.employee.personnel_number}:{access.employee.full_name}") == EXPECTED_ACTOR
            ],
            "Подтверждающий доступ администратора изменился.",
        )

        candidates = Employee.objects.filter(
            is_active=True, is_protected=False, status=Employee.Status.ACTIVE,
            accesses__role__code=ROLE,
        ).distinct().values_list("pk", "personnel_number", "full_name")
        employee_pk = exactly_one(
            [pk for pk, number, name in candidates if token("employee", f"{pk}:{number}:{name}") == EXPECTED_EMPLOYEE],
            "Согласованная карточка сотрудника изменилась.",
        )
        employee_rows = Employee.objects.filter(pk=employee_pk)
        if args.apply:
            employee_rows = employee_rows.select_for_update()
        employee = employee_rows.get()
        if (
            not employee.is_active or employee.is_protected or employee.status != Employee.Status.ACTIVE
            or token("employee", f"{employee.pk}:{employee.personnel_number}:{employee.full_name}") != EXPECTED_EMPLOYEE
        ):
            raise SystemExit("Согласованная карточка сотрудника изменилась.")

        access_query = EmployeeAccess.objects.filter(employee=employee, role__code=ROLE)
        shift_query = EmployeeShift.objects.filter(employee=employee)
        if args.apply:
            access_query = access_query.select_for_update(of=("self",))
            shift_query = shift_query.select_for_update()
        access = exactly_one(list(access_query.select_related("role")), "Изменился состав доступов горного мастера.")
        if (
            not access.is_active or not access.role.is_active or access.status != EmployeeAccess.Status.ACTIVATED
            or token("access", f"{access.pk}:{access.employee_id}:{access.primary_code_issued_at}:"
                     f"{access.activated_at}") != EXPECTED_ACCESS
        ):
            raise SystemExit("Состояние доступа изменилось после согласования.")

        shifts = list(shift_query)
        shift = exactly_one(
            [
                row for row in shifts
                if token("shift", f"{row.pk}:{row.employee_id}:{row.opened_at.isoformat()}") == EXPECTED_SHIFT
            ],
            "Согласованная смена не найдена.",
        )
        if (
            shift.workplace_code != ROLE or shift.shift_type != "night"
            or shift.opened_by_id != employee.pk or shift.equipment_id is not None
            or any(row.closed_at is None and row.pk != shift.pk for row in shifts)
        ):
            raise SystemExit("Состояние смен изменилось после согласования.")

        needs_close = shift.closed_at is None
        if args.apply:
            now = timezone.now()
            actor = actor_access.employee
            if needs_close:
                shift.closed_at = now
                shift.closed_by = actor
                shift.save(update_fields=("closed_at", "closed_by"))
                log_admin_action(actor, "Закрыта смена перед сбросом PIN", shift)

            if EmployeeShift.objects.filter(employee=employee, closed_at__isnull=True).exists():
                raise SystemExit("У сотрудника появилась открытая смена.")
            access.access_code = generate_unique_access_code()
            access.status = EmployeeAccess.Status.NOT_ACTIVATED
            access.primary_code_issued_at = now
            access.activated_at = None
            access.deactivated_at = None
            access.blocked_at = None
            access.block_reason = ""
            access.save(update_fields=(
                "access_code", "status", "primary_code_issued_at", "activated_at",
                "deactivated_at", "blocked_at", "block_reason",
            ))
            log_admin_action(actor, "Выдан новый первичный пинкод", access, new_value="PIN изменён")

    print(json.dumps({
        "operation": "close_and_reset_master_pin_20261203",
        "mode": "apply" if args.apply else "dry_run",
        "pending_shift_close": bool(needs_close and args.dry_run),
        "shift_closed": bool(needs_close and args.apply),
        "pin_reissued": args.apply,
    }))


if __name__ == "__main__":
    main()

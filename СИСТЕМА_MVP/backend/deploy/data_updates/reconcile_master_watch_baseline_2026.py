#!/usr/bin/env python3
"""Reconcile six approved mining-master baseline profiles from the OUP roster."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import date
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
MODEL_SHA256 = {
    "users/models.py": "1dce4155cd82a526b3800ae852542b0184ccc2e068a248e0caac29966ab35129",
    "shifts/models.py": "3ff55818a1688342862779733c0149a885610a7719bd408da6c2a4074339d27d",
    "rotations/models.py": "a4f293f486a13ddc1582db93d2dbe08e44d2e8e7b20b746ba083a76f738b2b3e",
}
SELECTOR_SALT = "copper.oup.master_watch_baseline.20261203.v1"
# Opaque selectors are derived on production. The public package contains no
# employee identifiers, names, contacts, or access records.
CHANGES = (
    (
        "b588edb5777abf88a1e38a7d99abdfadc16889dd11dd37cff309743cef1d6bb3",
        "schedule_12", 3, "schedule_12_1_2026", 2,
    ),
    (
        "5eb2e14415a457678e024f943bccd4da32698f06f763d0ca027409c4d10b5b83",
        None, None, "schedule_11_1_2026", 1,
    ),
    (
        "ba8fa79d6e0ee5579b10e545149801d679e79ed39210d1df109790183821f525",
        None, None, "schedule_12_1_2026", 1,
    ),
    (
        "3fe4b7f000848fa518d511a6cd01994d7f690ab20be44f678ff37ebd894f475f",
        "schedule_12", 4, "schedule_12_1_2026", 4,
    ),
    (
        "40df4cdcd0cc65e0ba074139fbc3fc52e3adb674eaba0d919cb4e7c7e04f263d",
        "schedule_12", 4, "schedule_11_1_2026", 2,
    ),
    (
        "4bef6fdfd7ae9972de8e9f35b52d10d04efa0d3437827a2738db6a6f5b024ae5",
        "schedule_12", 3, "schedule_12_1_2026", 3,
    ),
)
BRIGADE_COUNTS = {"schedule_11_1_2026": 2, "schedule_12_1_2026": 4}


def check_models():
    for name, expected in MODEL_SHA256.items():
        source = (APP / name).read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(source).hexdigest() != expected:
            raise SystemExit(f"Изменилась рабочая модель {name}.")


def profile(schedule, brigade):
    return (
        schedule.pk,
        brigade,
        f"{schedule.name} Бригада №{brigade}",
    )


def planned_values(employee, schedules, old_code, old_brigade, new_code, new_brigade):
    if (
        not employee.is_active
        or employee.status != employee.Status.ACTIVE
        or employee.is_protected
        or employee.watch_composition_id is not None
    ):
        raise SystemExit("Статус или состав одной из шести карточек изменился.")
    current = (employee.work_schedule_id, employee.brigade_number, employee.rotation)
    target = profile(schedules[new_code], new_brigade)
    if current == target:
        return None
    if old_code is None:
        expected = (None, None, target[2])
    else:
        expected = profile(schedules[old_code], old_brigade)
    if current != expected:
        raise SystemExit("Исходный график или бригада одной из шести карточек изменились.")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    check_models()
    sys.path.insert(0, str(APP))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django

    django.setup()
    from django.db import connection, transaction
    from django.utils import timezone
    from django.utils.crypto import salted_hmac

    from rotations.models import EmployeeWatchProfileChange
    from shifts.models import WatchPeriod
    from users.models import Employee, WorkSchedule

    if connection.vendor != "postgresql":
        raise SystemExit("Ожидается рабочая PostgreSQL.")
    if not date(2026, 11, 29) <= timezone.localdate() <= date(2026, 12, 14):
        raise SystemExit("Текущая дата вне согласованной вахты.")

    selectors = {selector for selector, *_ in CHANGES}
    pending = {}
    with transaction.atomic():
        with connection.cursor() as cursor:
            if args.dry_run:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SET LOCAL lock_timeout = '4s'")
            cursor.execute("SET LOCAL statement_timeout = '12s'")
            if args.apply:
                cursor.execute('LOCK TABLE "shifts_watchperiod" IN SHARE MODE')
        # This reconciles the current baseline before the period calendar is
        # initialized. It does not backfill dates or change saved shift records.
        if WatchPeriod.objects.exists():
            raise SystemExit("Появились периоды вахт, нужна новая сверка.")

        matched = {}
        for pk, number, name in Employee.objects.values_list("pk", "personnel_number", "full_name"):
            selector = salted_hmac(
                SELECTOR_SALT, f"{number}:{name}", algorithm="sha256"
            ).hexdigest()
            if selector in selectors:
                if selector in matched:
                    raise SystemExit("Найдена повторяющаяся карточка.")
                matched[selector] = pk
        if len(matched) != len(CHANGES):
            raise SystemExit("Не найдены все шесть сверенных карточек.")

        schedule_query = WorkSchedule.objects.filter(
            code__in={*BRIGADE_COUNTS, "schedule_12"}, is_active=True
        ).order_by("pk")
        employee_query = Employee.objects.filter(pk__in=matched.values()).order_by("pk")
        if args.apply:
            schedule_query = schedule_query.select_for_update()
            employee_query = employee_query.select_for_update()
        schedules = {schedule.code: schedule for schedule in schedule_query}
        if set(schedules) != {*BRIGADE_COUNTS, "schedule_12"} or any(
            schedules[code].brigade_count != count for code, count in BRIGADE_COUNTS.items()
        ):
            raise SystemExit("Справочник графиков изменился.")
        employees = {employee.pk: employee for employee in employee_query}
        if len(employees) != len(CHANGES) or EmployeeWatchProfileChange.objects.filter(
            employee_id__in=matched.values()
        ).exists():
            raise SystemExit("Появились ранее зарегистрированные изменения профиля.")

        for selector, old_code, old_brigade, new_code, new_brigade in CHANGES:
            employee = employees[matched[selector]]
            current_selector = salted_hmac(
                SELECTOR_SALT,
                f"{employee.personnel_number}:{employee.full_name}",
                algorithm="sha256",
            ).hexdigest()
            if current_selector != selector:
                raise SystemExit("Идентификатор карточки изменился.")
            values = planned_values(employee, schedules, old_code, old_brigade, new_code, new_brigade)
            if values is not None:
                pending[employee.pk] = values

        if args.apply:
            check_models()
            with connection.cursor() as cursor:
                for pk, values in pending.items():
                    cursor.execute(
                        'UPDATE "users_employee" '
                        'SET "work_schedule_id" = %s, "brigade_number" = %s, "rotation" = %s '
                        'WHERE "id" = %s AND "is_active" AND NOT "is_protected"',
                        (*values, pk),
                    )
                    if cursor.rowcount != 1:
                        raise SystemExit("Карточка не обновлена. Изменения отменены.")

    print(json.dumps({
        "operation": "reconcile_master_watch_baseline_2026",
        "mode": "apply" if args.apply else "dry_run",
        "employee_cards_matched": len(CHANGES),
        "employee_cards_changed": len(pending) if args.apply else 0,
        "employee_cards_pending": 0 if args.apply else len(pending),
    }))


if __name__ == "__main__":
    main()

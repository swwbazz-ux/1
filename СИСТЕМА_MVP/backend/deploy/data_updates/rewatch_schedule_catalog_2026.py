#!/usr/bin/env python3
"""Add the two reference schedules from Copper Resources order OD-0267."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
EXPECTED_BASE = "34d9257d9a3cd30437225b760b407abf2aa0a879"
SCHEDULES = (
    ("schedule_11_1_2026", "График №11/1 (ПЕРЕВАХТОВКА)", 2),
    (
        "schedule_12_1_2026",
        "График сменности №12/1 (2-х сменный, 4-х бригадный)(ПЕРЕВАХТОВКА)",
        4,
    ),
)
OFFICIAL_START = date(2026, 9, 1)
OFFICIAL_END = date(2026, 12, 31)
SCHEDULE_NUMBER = re.compile(r"(?<!\d)(11|12)\s*/\s*1(?!\d)")


def missing_schedules(existing):
    missing = []
    for number, expected in zip(("11", "12"), SCHEDULES, strict=True):
        code, name, brigade_count = expected
        matches = []
        for item in existing:
            match = SCHEDULE_NUMBER.search(item.name)
            if item.code == code or (match and match.group(1) == number):
                matches.append(item)
        if not matches:
            missing.append(expected)
            continue
        if len(matches) != 1:
            raise SystemExit(f"Найдено несколько записей графика {number}/1.")
        found = matches[0]
        if (found.code, found.name, found.brigade_count, found.is_active) != (
            code, name, brigade_count, True
        ):
            raise SystemExit(f"Существующую запись графика {number}/1 нужно проверить.")
    return missing


def check_base():
    if (APP / "DEPLOYED_COMMIT").read_text(encoding="utf-8").strip() != EXPECTED_BASE:
        raise SystemExit("Изменилась версия рабочего приложения.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    options = parser.parse_args()

    check_base()
    sys.path.insert(0, str(APP))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django

    django.setup()
    from django.db import connection, transaction
    from django.utils import timezone

    from users.models import WorkSchedule

    if connection.vendor != "postgresql":
        raise SystemExit("Ожидается рабочая PostgreSQL.")
    if not OFFICIAL_START <= timezone.localdate() <= OFFICIAL_END:
        raise SystemExit("Текущая дата вне периода действия графиков ОД-0267.")

    with transaction.atomic():
        with connection.cursor() as cursor:
            if options.dry_run:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SET LOCAL lock_timeout = '4s'")
            cursor.execute("SET LOCAL statement_timeout = '12s'")
            if options.apply:
                cursor.execute('LOCK TABLE "users_workschedule" IN SHARE ROW EXCLUSIVE MODE')
        pending = missing_schedules(list(WorkSchedule.objects.order_by("pk")))
        if options.apply:
            check_base()
            for code, name, brigade_count in pending:
                schedule = WorkSchedule(code=code, name=name, brigade_count=brigade_count)
                schedule.full_clean()
                schedule.save(force_insert=True)

    print(json.dumps({
        "operation": "rewatch_schedule_catalog_2026",
        "mode": "apply" if options.apply else "dry_run",
        "schedules": len(pending),
        "employee_cards_changed": 0,
    }))


if __name__ == "__main__":
    main()

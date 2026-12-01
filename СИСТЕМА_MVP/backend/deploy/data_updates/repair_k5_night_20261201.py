"""Correct excavator 5 loads in the production night of 1–2 December 2026."""

import argparse
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def repair(*, apply):
    from django.db import transaction

    from core.models import lock_production_state
    from references.models import Equipment, RockType
    from trips.models import Trip, TripStatus
    from trips.trip_creation import resolve_required_trip_measurements

    local_tz = ZoneInfo("Asia/Vladivostok")
    start = datetime(2026, 12, 1, 19, tzinfo=local_tz)
    end = datetime(2026, 12, 2, 7, tzinfo=local_tz)
    with transaction.atomic():
        if apply:
            lock_production_state()
        excavator = Equipment.objects.get(equipment_type__name="Экскаватор", garage_number="5")
        loose = RockType.objects.get(name="Рыхлая порода")
        hard = RockType.objects.get(name="Скальная порода", is_active=True)
        night_trips = Trip.objects.filter(
            excavator=excavator,
            loaded_at__gte=start,
            loaded_at__lt=end,
        ).exclude(status=TripStatus.CANCELLED)
        trips = night_trips.filter(rock_type=loose).select_related("truck__model").order_by("pk")
        if apply:
            trips = trips.select_for_update(of=("self",))
        changes = [
            (trip, *resolve_required_trip_measurements(trip.truck, hard))
            for trip in trips
        ]
        result = {
            "mode": "apply" if apply else "dry_run",
            "matched": len(changes),
            "completed": sum(trip.status == TripStatus.COMPLETED for trip, _, _ in changes),
            "before_volume_m3": str(sum((trip.volume_m3 or Decimal(0) for trip, _, _ in changes), Decimal(0))),
            "after_volume_m3": str(sum((volume for _, volume, _ in changes), Decimal(0))),
            "before_tonnage": str(sum((trip.tonnage or Decimal(0) for trip, _, _ in changes), Decimal(0))),
            "after_tonnage": str(sum((tonnage for _, _, tonnage in changes), Decimal(0))),
        }
        if apply and changes:
            for trip, volume, tonnage in changes:
                trip.rock_type = hard
                trip.volume_m3 = volume
                trip.tonnage = tonnage
            Trip.objects.bulk_update([trip for trip, _, _ in changes], ["rock_type", "volume_m3", "tonnage"])
        if apply:
            from trips.views import dispatcher_shift_report_for_equipment

            if night_trips.filter(rock_type=loose).exists():
                raise RuntimeError("Excavator 5 still has misclassified loads in the confirmed window.")
            persisted = list(night_trips.select_related("truck", "excavator", "rock_type", "dump_point"))
            completed = [trip for trip in persisted if trip.status == TripStatus.COMPLETED]
            report = dispatcher_shift_report_for_equipment(excavator, shift_trips=persisted)
            result.update({
                "report_metrics": report["metrics"],
                "completed_night_volume_m3": str(sum((trip.volume_m3 or Decimal(0) for trip in completed), Decimal(0))),
                "completed_night_tonnage": str(sum((trip.tonnage or Decimal(0) for trip in completed), Decimal(0))),
            })
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    import django

    django.setup()
    print(json.dumps(repair(apply=args.apply), ensure_ascii=False))


if __name__ == "__main__":
    main()

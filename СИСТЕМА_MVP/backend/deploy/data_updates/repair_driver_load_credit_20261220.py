"""Attach exactly one verified driver-reported load to its operator shift."""
import argparse
from datetime import timezone
import hashlib
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

TRIP_ID = 22621
EXPECTED = "2d84a16c167a26f5064ede429bc0aef9958e79da3fb8e72728ed88011286fa29"


def fingerprint(trip, shift):
    # Compare with the encrypted incident report at its timestamp precision.
    def stamp(value):
        return value.astimezone(timezone.utc).isoformat(timespec="seconds")

    fields = (
        trip.pk, trip.truck_id, trip.excavator_id, shift.pk, stamp(shift.opened_at),
        stamp(trip.loaded_at), stamp(trip.completed_at), trip.unloading_shift_id,
        trip.actual_dump_point_id, str(trip.volume_m3.normalize()),
    )
    return hashlib.sha256("|".join(map(str, fields)).encode("ascii")).hexdigest()


def repair(*, apply):
    from django.db import transaction

    from core.models import lock_production_state
    from core.offline_sync import _operator_shift_at_load
    from shifts.services import aggregate_completed_trip_facts_by_shift, normalize_trip_facts
    from trips.models import Trip, TripStatus

    with transaction.atomic():
        if apply:
            lock_production_state()
        trips = Trip.objects.select_related("excavator", "unloading_shift")
        if apply:
            trips = trips.select_for_update(of=("self",))
        trip = trips.get(pk=TRIP_ID, status=TripStatus.COMPLETED, cancelled_at__isnull=True,
                         superseded_by__isnull=True, load_time_source="driver_device",
                         driver__isnull=False, driver_participation_recorded=True,
                         loaded_at__isnull=False, completed_at__isnull=False, volume_m3__gt=0,
                         actual_dump_point__isnull=False, unloading_shift__isnull=False)
        shift = _operator_shift_at_load(trip.excavator, trip.loaded_at)
        if not shift or fingerprint(trip, shift) != EXPECTED:
            raise RuntimeError("The trip or the loading shift changed.")
        if (trip.driver_control_shift_id != trip.unloading_shift_id
                or trip.driver_id != trip.unloading_shift.employee_id
                or trip.truck_id != trip.unloading_shift.equipment_id
                or trip.is_carryover != (shift.shift_type != trip.unloading_shift.shift_type)
                or trip.dump_point_id != trip.actual_dump_point_id
                or trip.assigned_dump_point_id != trip.actual_dump_point_id):
            raise RuntimeError("Unexpected driver or route.")
        actions = set(trip.client_actions.values_list("action_type", "actor_id"))
        if actions != {("driver_manual_loaded", trip.driver_id), ("driver_manual_completed", trip.driver_id)}:
            raise RuntimeError("Unexpected load history.")
        if (trip.loading_shift_id, trip.excavator_operator_id) == (shift.pk, shift.employee_id):
            return "already_applied"
        if trip.loading_shift_id is not None or trip.excavator_operator_id is not None:
            raise RuntimeError("Refusing to overwrite an existing operator or shift.")
        if not apply:
            return "eligible"

        def facts():
            totals = aggregate_completed_trip_facts_by_shift(loading_shift_ids=[shift.pk])["loading"]
            return normalize_trip_facts(totals.get(shift.pk))

        before = facts()
        trip.loading_shift = shift
        trip.excavator_operator_id = shift.employee_id
        trip.save(update_fields=["loading_shift", "excavator_operator"])
        trip.refresh_from_db()
        after = facts()
        if (trip.loading_shift_id != shift.pk or trip.excavator_operator_id != shift.employee_id
                or fingerprint(trip, shift) != EXPECTED
                or after["trip_count"] != before["trip_count"] + 1
                or after["volume_m3"] != before["volume_m3"] + trip.volume_m3):
            raise RuntimeError("Shift total check failed.")
        return "applied_once"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    import django
    django.setup()
    print("DRIVER_LOAD_CREDIT_OK", repair(apply=args.apply))


if __name__ == "__main__":
    main()

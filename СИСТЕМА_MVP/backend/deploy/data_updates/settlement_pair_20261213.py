"""One reviewed two-place correction on the December arrival draft.

Use the protected data receiver. Only opaque pair digests leave the private
rehearsal. Validate the two identities, both addresses and the incoming holder
together, so a change of either occupant stops the swap. Never replay a swap.
"""
import argparse
from datetime import date
import hashlib
from itertools import permutations
import json
import os
from pathlib import Path
import sys


SOURCE = "22f078dc454735be7ff2fbb4d9f6e76733e615567718868e44b2d04c95b54b24"
TARGET = "489ec5bedc88563d50b3fa05382a9ac7937a7e10833ca53ea792fbb520ffb5e6"


def require(condition):
    if not condition:
        raise ValueError("Draft correction precondition failed")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).digest()


def person_key(person):
    return (" ".join(person.full_name.upper().replace("Ё", "Е").split()),
            str(person.personnel_number or "").strip().lstrip("0"))


def location(bed):
    return (bed.room.dormitory.number, bed.room.number, bed.block, bed.position)


def assignment_key(code, beds, people, seats):
    return digest([location(beds[code]), person_key(people[seats[code]["employee"]])])


def pair_state(board, beds, people):
    # One digest combines two complete assignments and their watch holder.
    # No individual identifiers, names or bed codes in the release or logs.
    prefix = digest(person_key(board.incoming_watch_holder))
    seat_keys = {code: assignment_key(code, beds, people, board.beds) for code in board.beds}
    for a, b in permutations(seat_keys, 2):
        stamp = hashlib.sha256(prefix + seat_keys[a] + seat_keys[b]).hexdigest()
        if stamp in (SOURCE, TARGET):
            return a, b, stamp
    raise ValueError("Reviewed draft pair not found")


def check_block(bed, beds, projected, work):
    shifts = [work[projected[code]["employee"]]["shift"] for code, other in beds.items()
              if (other.room_id, other.block) == (bed.room_id, bed.block) and code in projected]
    require(all(shifts.count(shift) < 3 for shift in ("day", "night")))


def run(*, apply):
    from django.db import transaction
    from settlement.crew_conflicts import preparation_work
    from settlement.housing_preparation import assign_preparation_bed
    from settlement.models import HousingPreparation, PhysicalBed
    from settlement.preparation_import import preparation_import_storage, preparation_queue
    from settlement.preparation_people import preparation_excluded_people
    from users.excavator_machine_access import personnel_only
    from users.models import Employee

    query = HousingPreparation.objects.filter(
        state=HousingPreparation.State.DRAFT, activated_at__isnull=True,
        incoming_watch_seat="b", outgoing_watch_seat="a",
        arrival_from=date(2026, 12, 13), arrival_until=date(2026, 12, 14),
    )
    ref = query.get()
    storage = preparation_import_storage(ref)
    with storage.locked(), transaction.atomic():
        board = (query.select_for_update() if apply else query).get(pk=ref.pk)
        previous = board.beds
        revision = board.revision
        assigned = {seat["employee"] for seat in previous.values()}
        require(len(assigned) == len(previous))
        people = Employee.objects.only("pk", "full_name", "personnel_number", "sex").in_bulk(assigned)
        require(assigned == people.keys())
        beds = {bed.stable_id: bed for bed in PhysicalBed.objects.select_related("room__dormitory").filter(
            stable_id__in=list(previous), room__dormitory__number__in=("5", "6"),
            room__dormitory__kind="own", room__dormitory__is_active=True,
        )}
        require(previous.keys() == beds.keys())
        a, b, state = pair_state(board, beds, people)
        changed = state == SOURCE
        pair = {previous[code]["employee"] for code in (a, b)}
        require(len(pair) == 2 and personnel_only(Employee.objects.filter(
            pk__in=pair, is_active=True, status=Employee.Status.ACTIVE,
        )).count() == 2)
        require(all(board.arrival_decisions.get(str(pk), {}).get("coming") is not False for pk in pair))
        draft = storage.load()
        if draft:
            queue = preparation_queue(board, draft)
            require(pair.isdisjoint(preparation_excluded_people(queue)))
            for row in (queue or {}).get("excluded", []):
                require(all(not entry or entry["id"] not in pair
                            for entry in [row.get("employee"), *row.get("choices", [])]))

        projected = previous.copy()
        if changed:
            projected[a], projected[b] = previous[b], previous[a]
        work = preparation_work(board)
        for code in (a, b):
            bed = beds[code]
            require(bed.room.transfer_status == "transferred")
            target_person = people[projected[code]["employee"]]
            require(bed.room.sex_restriction in ("unknown", target_person.sex + "_only"))
            check_block(bed, beds, projected, work)

        expected = hashlib.sha256(
            digest(person_key(board.incoming_watch_holder)) +
            assignment_key(a, beds, people, projected) + assignment_key(b, beds, people, projected)
        ).hexdigest()
        require(expected == TARGET)
        write = apply and changed
        if write:
            # Use exactly the clerk's own move/swap path, preserving shift and import metadata.
            assign_preparation_bed(board_id=board.pk, data={
                "revision": revision, "source_bed": a, "bed": b,
            })
        after = query.get(pk=board.pk)
        require(after.revision == revision + int(write))
        require(after.beds == (projected if apply else previous))
        require(after.arrival_decisions == board.arrival_decisions)
        require(pair_state(after, beds, people)[2] == (TARGET if apply else state))
        require({k for k in previous if previous[k] != after.beds[k]} == ({a, b} if write else set()))
        proof = digest(sorted((location(beds[k]), person_key(people[v["employee"]])[0])
                              for k, v in after.beds.items())).hex()
        return dict(mode="apply" if apply else "dry_run", updated=2 if write else 0,
                    assigned=len(previous), others_unchanged=True, reread=True,
                    target_verified=True, already_done=not changed,
                    revision_from=revision, revision_to=after.revision, proof=proof)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    django.setup()
    print("PAIR_RESULT", json.dumps(run(apply=args.apply), sort_keys=True))


if __name__ == "__main__":
    main()

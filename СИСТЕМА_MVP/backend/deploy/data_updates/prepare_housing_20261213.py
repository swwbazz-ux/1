"""One-off move of reviewed places in the 13–14 December preparation only.

Use the data receiver with its dry run and verified database backup. This file
contains only opaque, snapshot-bound comparisons, no personnel records. An
existing seat is moved intact, including its import link and shift.
"""
import argparse
from collections import Counter
from datetime import date
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys


def name_key(value):
    return " ".join(value.upper().replace("Ё", "Е").split())


def number_key(value):
    return str(value or "").strip().lstrip("0")


def fingerprint(places):
    data = json.dumps(sorted(places.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def selector(places):
    # Derive a namespace from three unchanged rooms of the target draft.
    # This prevents matching a public selector against a guess at a single
    # surname, a personnel number or a bed code in isolation.
    anchors = {key: name_key(v) for key, v in places.items()
               if key.startswith(("5/10/", "5/11/", "6/40/"))}
    if len(anchors) != 18:
        raise ValueError("Reference rooms changed")
    namespace = bytes.fromhex(fingerprint(anchors))

    def tag(*values):
        return hmac.new(namespace, json.dumps(values, ensure_ascii=False).encode(), "sha256").hexdigest()[:32]
    return tag


def identity(tag, employee):
    return tag("person", number_key(employee.personnel_number), name_key(employee.full_name))


def bed_key(bed):
    return f"{bed.room.dormitory.number}/{bed.room.number}/{bed.block}/{bed.position}"


def addresses(beds, keys, people):
    return {keys[code]: name_key(people[seat["employee"]].full_name) for code, seat in beds.items()}


def require(ok):
    if not ok:
        raise ValueError("Inconsistent housing update")


# (person selector, expected source or None for a new seat, destination selector)
LEADER = "6fad7dff97c743c3ef2d925ebbf8422f"
BEFORE = "93ae1d3d65b375fbd066e5c4072e3ca0ceac6bd082c6f4b7b8f59ee6e21a112e"
AFTER = "69687505cc79cace378dfd10bdb4ddc81d544b89992cb1e8eb0ecfa39f58fa9a"
CHANGES = (
    ('19f2036cdc478188d67d953fcff0e82c', None, '6ba547c9291982c89aacb43711bcac08'),
    ('b7f43fac8998018f79cc39c44e09aa27', '04c1e60867c25a57e90007839df3e98a', 'b01f79b21b91de7adf235f198639dd60'),
    ('0af95f00ced552d436f95ac4ed0c949f', 'a1ac3ba214a2172b50a811f353385f67', '7b7228950139fe0bf0db84cf40664972'),
    ('9894e1642c07cc02bfd85aba35efc18e', 'b01f79b21b91de7adf235f198639dd60', 'a1ac3ba214a2172b50a811f353385f67'),
    ('22319429fb33d9ba836a2c8966b42e0f', 'c8c2e8ac0e18a78ae972e3a66a6c8526', '3789a5a7200c2103d42bc8f9274dc222'),
    ('47133ce8eaf1d26e9c4ad0e0013deec3', 'fa9f4f3e00a2926e74094d42dc1ad87a', '421c846db9a4fe7ad02bfaed4fef0b40'),
    ('483544a30ef61f975ef7d66a3d6fd784', 'c4faf3439f92441ac901ba0da0bc87a5', '70ead967785d9db34d4eeca374391a34'),
    ('0b54db4dd7a7cb30669447f174946b74', '6825fd8916a14c62e88059a8584b5b84', 'c8c2e8ac0e18a78ae972e3a66a6c8526'),
    ('55cc3b56bda165676ac15314a333d914', '199821830edc799ce99b06d7c8dbb006', 'b405c9f6bc245ec01c6edf8d91942d92'),
    ('124e0c719327d184552660b20089652c', 'ecea8e1412ec3c7c86db0775899fe3cc', 'd81c6e4c20f3b9cd043a100704cae43e'),
    ('15c36364225de9034375bef1701cc678', '093052578fff4bbb66c879d67d88c402', '070c9dc1f672f1403d56f97592568019'),
    ('3bfbc37cbd3a9474073423078fb51919', 'b405c9f6bc245ec01c6edf8d91942d92', '199821830edc799ce99b06d7c8dbb006'),
    ('4c734c93929d63d34c0c149d4ef72360', 'a332349b80115f3b695e07216fc7003c', '730f5c6d9663b8476429aa880e3ba207'),
    ('b747e4e7e703012e7164d0a7342bbc39', 'f38118a78e98a76b946264c5c37e72f7', 'a332349b80115f3b695e07216fc7003c'),
    ('b35f6f813682118ef309217d84e50106', '6ba547c9291982c89aacb43711bcac08', '7d2f38668772e7a4c8cafb07987fca3c'),
    ('a74a3b0dd84d6012eedb1d571601fe7d', '3789a5a7200c2103d42bc8f9274dc222', 'b1b2fdf86f2c45d381ae38bb62ade345'),
    ('4125d42ceef83fa8e60ae6eb0d5d8ce0', '1f725031bd08e1d67722fc44262efae6', '7dbab0cad6aa9a618040eaee101d9cc5'),
    ('5e377229207e7798fd34fe284dc7685d', '70ead967785d9db34d4eeca374391a34', '6fda4517982c19f673975910b5ff64d9'),
    ('28f9f1160df835077663dfe0945eb59b', '6fda4517982c19f673975910b5ff64d9', 'f2b472ca3e0502cd23dc4c113905fe0d'),
    ('0ed8d1080b7f31713740f7c553deaf09', 'f2b472ca3e0502cd23dc4c113905fe0d', '4750e40fee92182222a93abc1c2346b2'),
    ('2d988b4fb057bdc65cb9903967c10c82', '596512dd5cae13fc13ef392b129f67a8', 'f38118a78e98a76b946264c5c37e72f7'),
    ('85736b29e2c14e9e6d40ff9fb19933f8', 'b1b2fdf86f2c45d381ae38bb62ade345', 'c4faf3439f92441ac901ba0da0bc87a5'),
    ('e3a7ac93062d6e7a036294e1e48a2a3b', '9c9064b951bb58d2c21782acf3a5fc43', 'c137e9b74d1dc1dfc64a632432ba642a'),
    ('2a3d2fc644074056ffc72f99178c6807', 'd08c73d483fcaa5d1174ae3c34228bb8', '721dee1f04c4bcbae229f1ecd9b8d6bb'),
    ('237bd64bfbbb6c8bd3b6ba34e435671d', None, '505692a638b844c581c98d081839af8a'),
    ('fb78efc55c58e52de02ca19709e83313', '7b7228950139fe0bf0db84cf40664972', 'a57b5574c000da8da84cf1eb9b3ed593'),
)


def excluded_ids(board, draft):
    from settlement.preparation_import import preparation_queue
    from settlement.preparation_people import preparation_excluded_people

    excluded = {int(key) for key, decision in board.arrival_decisions.items()
                if decision.get("coming") is False}
    if draft:
        queue = preparation_queue(board, draft)
        excluded.update(preparation_excluded_people(queue))
        for row in (queue or {}).get("excluded", []):
            for person in [row.get("employee"), *row.get("choices", [])]:
                if person:
                    excluded.add(person["id"])
    return excluded


def project(board, physical, people, eligible, holder, excluded):
    # All keys are derived again from the locked board, never from row order.
    keys = {b.stable_id: bed_key(b) for b in physical}
    require(len(keys) == len(set(keys.values())) and set(board.beds) <= keys.keys())
    previous = board.beds
    old_places = addresses(previous, keys, people)
    tag = selector(old_places)
    require(holder is not None and identity(tag, holder) == LEADER)
    existing = {seat["employee"]: code for code, seat in previous.items()}
    require(len(existing) == len(previous))
    targets = {tag("bed", keys[b.stable_id]): b for b in physical
               if b.room.transfer_status == "transferred"}
    roster = {}
    for pk in eligible:
        person = people[pk]
        if person.personnel_number:
            token = identity(tag, person)
            require(token not in roster)
            roster[token] = person

    require(len(CHANGES) == len({row[0] for row in CHANGES}) == len({row[2] for row in CHANGES}))
    reasons = Counter()
    pending = {}
    for token, src, dst in CHANGES:
        person = roster.get(token)
        bed = targets.get(dst)
        if not person or not bed or (src and src not in targets):
            reasons["unavailable"] += 1
            continue
        target = bed.stable_id
        require(not keys[target].startswith("5/9/"))
        require(keys[target] not in {"5/2/B/2", "6/1/B/3", "5/2/A/1"})
        if existing.get(person.pk) == target:
            reasons["already"] += 1
            continue
        if person.pk in excluded:
            reasons["declined"] += 1
            continue
        origin = targets[src].stable_id if src else None
        if existing.get(person.pk) != origin:
            reasons["source_changed"] += 1
            continue
        restriction = bed.room.sex_restriction
        if restriction in {"male_only", "female_only"} and restriction != person.sex + "_only":
            reasons["incompatible"] += 1
            continue
        if not origin and any(name_key(person.full_name) == v for v in old_places.values()):
            reasons["ambiguous"] += 1
            continue
        pending[target] = (origin, person.pk)

    # Propagate conflicts back along each chain. A cycle is valid only when
    # every occupant is moving to a reviewed destination within this operation.
    while True:
        origins = {src for src, _ in pending.values() if src}
        blocked = set(pending).intersection(previous) - origins
        if not blocked:
            break
        for dest in blocked:
            pending.pop(dest)
            reasons["occupied"] += 1
    updated = {key: value for key, value in previous.items() if key not in origins}
    require(not set(updated).intersection(pending))
    for dest, (origin, pk) in pending.items():
        updated[dest] = previous[origin] if origin else {"employee": pk, "shift": ""}
    final = {seat["employee"]: code for code, seat in updated.items()}
    require(len(final) == len(updated) == len(previous) + len(pending) - len(origins))
    require(all(pk in final and updated[final[pk]] == previous[code] for pk, code in existing.items()))
    require(all(final[pk] == dest for dest, (_, pk) in pending.items()))
    require(all(previous.get(code) == updated.get(code) for code, key in keys.items()
                if key in {"5/2/B/2", "6/1/B/3", "5/2/A/1"}))
    after = addresses(updated, keys, people)
    require(all(old_places.get(key) == value for key, value in after.items() if key.startswith("5/9/")))
    require(len(pending) + sum(reasons.values()) == len(CHANGES))
    return updated, {
        "before": len(previous), "after": len(updated),
        "snapshot_match": fingerprint(old_places) == BEFORE, "target_match": fingerprint(after) == AFTER,
        "moves": len(origins), "additions": len(pending) - len(origins), "skipped": dict(reasons),
        "held_free": all(k not in after for k in ("5/2/B/2", "6/1/B/3")),
        "reserved_room_pending": sum(k.startswith("5/9/") for k in after),
        "preserved": len(existing),
        "proof": tag("result", sorted(keys[dst] for dst in pending)),
    }


def run(*, apply):
    from django.db import transaction
    from settlement.models import HousingPreparation, PhysicalBed
    from settlement.preparation_import import preparation_import_storage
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
        old_revision = board.revision
        draft = storage.load()
        excluded = excluded_ids(board, draft)
        physical = list(PhysicalBed.objects.select_related("room__dormitory").filter(
            room__dormitory__number__in=("5", "6"), room__dormitory__is_active=True,
            room__dormitory__kind="own",
        ))
        eligible = set(personnel_only(Employee.objects.filter(
            is_active=True, status=Employee.Status.ACTIVE,
        )).values_list("pk", flat=True))
        people = Employee.objects.only("pk", "personnel_number", "full_name", "sex").in_bulk(
            eligible | {seat["employee"] for seat in board.beds.values()}
        )
        updated, summary = project(board, physical, people, eligible, board.incoming_watch_holder, excluded)
        changed = updated != board.beds
        if apply and changed:
            count = query.filter(pk=board.pk, revision=old_revision).update(
                beds=updated, revision=old_revision + 1,
            )
            require(count == 1)
        check = query.get(pk=board.pk)
        require(check.revision == old_revision + int(apply and changed))
        require(check.beds == (updated if apply else board.beds))
        require(check.arrival_decisions == board.arrival_decisions)
        return {**summary, "mode": "apply" if apply else "dry_run", "saved": apply and changed,
                "revision_from": old_revision, "revision_to": check.revision, "reread_ok": True}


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
    print("HOUSING_RESULT", json.dumps(run(apply=args.apply), sort_keys=True))


if __name__ == "__main__":
    main()

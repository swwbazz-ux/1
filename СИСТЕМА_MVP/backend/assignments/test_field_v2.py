import base64
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from django.db import connection, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from core.models import OfflineFieldEvent, bump_operational_state, lock_production_state
from references.models import Equipment, EquipmentType, DumpPoint, RockType
from shifts.models import EmployeeShift
from users.models import Employee, EmployeeAccess, Role
from users.protected_cards import allow_protected_card_write
from .field_signing import PROTOCOL, ENROLLMENT
from .models import AssignmentStatus, HaulAssignment, ExcavatorPlacement
from . import test_field_sync as legacy_tests


def enc(v):
    return base64.urlsafe_b64encode(v).decode().rstrip("=")


class MasterFieldV2Fixture:
    login = legacy_tests.MasterFieldSyncTests.login

    def setUp(self):
        self.role, _ = Role.objects.get_or_create(
            code="mining_master", defaults={"name": "Горный мастер"}
        )
        self.employee = Employee.objects.create(
            full_name="Мастер тестовый", phone="+79991234567", status=Employee.Status.ACTIVE
        )
        self.access = EmployeeAccess.objects.create(
            employee=self.employee,
            role=self.role,
            access_code="111222",
            status=EmployeeAccess.Status.ACTIVATED,
        )
        self.truck = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name="Самосвал"), garage_number="31"
        )
        self.exc = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name="Экскаватор"), garage_number="1"
        )
        self.device = str(uuid4())
        self.url = "/mining-master/tablet/field-sync/"
        self.local = str(uuid4())
        self.signer = ec.generate_private_key(ec.SECP256R1())
        self.login(self.access)
        self.grant = self.enroll(self.signer).json()
        self.now = timezone.now() - timedelta(seconds=30)

    def enroll(self, signer):
        pt = signer.public_key().public_numbers()
        key = {
            "kty": "EC",
            "crv": "P-256",
            "x": enc(pt.x.to_bytes(32, "big")),
            "y": enc(pt.y.to_bytes(32, "big")),
        }
        return self.client.post(
            self.url,
            {"op": "enroll", "protocol": PROTOCOL, "device_id": self.device, "public_key": key},
            content_type="application/json",
        )

    def event(self, kind, seq, payload=None, base=None, deps=None):
        actor = self.grant["snapshot"]["actor"]
        return {
            "id": str(uuid4()),
            "type": kind,
            "sequence": seq,
            "device_id": self.device,
            "format_version": 2,
            "occurred_at": (self.now + timedelta(seconds=seq)).isoformat(),
            "actor_key": actor["key"],
            "actor_id": actor["id"],
            "actor_access_id": actor["access_id"],
            "actor_generation": actor["generation"],
            "local_shift_id": self.local,
            "server_shift_id": None,
            "depends_on": deps or [],
            "payload": payload or {},
            "base_payload": base,
        }

    def envelope(self, e):
        raw = json.dumps(e, separators=(",", ":"), ensure_ascii=False).encode()
        der = self.signer.sign(raw, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        return {
            "event": e,
            "protocol": PROTOCOL,
            "ticket": self.grant["ticket"],
            "signed_bytes": enc(raw),
            "signature": enc(r.to_bytes(32, "big") + s.to_bytes(32, "big")),
        }

    def post(self, e):
        return self.client.post(self.url, self.envelope(e), content_type="application/json").json()

    def open(self):
        e = self.event("shift.open", 1)
        r = self.post(e)
        self.assertEqual(r["status"], "applied", r.get("message"))
        return e

class HistoricalShiftCloseTests(MasterFieldV2Fixture, TestCase):
    root = "/mining-master/tablet/"

    def previous_close(self):
        shift = EmployeeShift.objects.create(
            employee=self.employee, opened_by=self.employee, workplace_code="mining_master",
            shift_type="day", opened_at=self.now - timedelta(hours=1),
        )
        self.grant = self.client.get(self.url, {"protocol": PROTOCOL, "device_id": self.device}).json()
        self.local = self.grant["snapshot"]["shift"]["local_shift_id"]
        event = {**self.event("shift.close", 1), "server_shift_id": shift.pk, "previous_event_id": None}
        return shift, event

    def reissue_previous_pin(self):
        EmployeeAccess.objects.filter(pk=self.access.pk).update(
            access_code="593417", status=EmployeeAccess.Status.NOT_ACTIVATED,
            primary_code_issued_at=timezone.now(),
        )

    @override_settings(ALLOWED_HOSTS=["testserver", "mining-master.driverform.ru"])
    def test_signed_close_before_pin_reissue_allows_next_masters_first_pin_and_work(self):
        old_shift, original = self.previous_close()
        envelope = self.envelope(original)
        self.reissue_previous_pin()
        new_master = Employee.objects.create(
            full_name="Следующий мастер QA", phone="+79000002214", status=Employee.Status.NOT_ACTIVATED,
        )
        new_access = EmployeeAccess.objects.create(
            employee=new_master, role=self.role, access_code="374829",
            status=EmployeeAccess.Status.NOT_ACTIVATED, primary_code_issued_at=timezone.now(),
        )
        host = "mining-master.driverform.ru"
        request = {"secure": True, "HTTP_HOST": host}
        self.client = Client(enforce_csrf_checks=True)

        def post(path, data, **kwargs):
            return self.client.post(
                path, data, HTTP_ORIGIN=f"https://{host}",
                HTTP_X_CSRFTOKEN=self.client.cookies["csrftoken"].value, **request, **kwargs,
            )

        login, activate = self.root + "login/", self.root + "activate/"
        self.assertEqual(self.client.get(login, {"intent": "login"}, **request).status_code, 200)
        self.assertRedirects(
            post(login, {"phone": new_master.phone, "access_code": new_access.access_code, "intent": "login"}),
            activate, fetch_redirect_response=False,
        )
        self.assertRedirects(
            post(activate, {"new_access_code": "864286", "confirm_access_code": "864286"}),
            self.root, fetch_redirect_response=False,
        )
        new_access.refresh_from_db()
        self.assertEqual(new_access.status, EmployeeAccess.Status.ACTIVATED)
        self.assertFalse(EmployeeShift.objects.filter(employee=new_master).exists())
        self.assertEqual(self.client.get(
            self.url, {"protocol": PROTOCOL, "device_id": self.device}, **request,
        ).json()["snapshot"]["blocking_shift"]["server_id"], old_shift.pk)

        response = post(self.url, envelope, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["reconciliation"], "replayed_historical_close")
        self.assertNotIn("snapshot", response.json())
        old_shift.refresh_from_db()
        self.assertEqual(old_shift.closed_at, self.now + timedelta(seconds=1))
        record = OfflineFieldEvent.objects.get(event_id=original["id"])
        self.assertEqual(record.context_snapshot["signed_bytes"], envelope["signed_bytes"])
        self.assertEqual(record.context_snapshot["signature"], envelope["signature"])
        self.assertEqual(record.shift_id, old_shift.pk)

        self.assertRedirects(post(self.root, {"action": "start_shift"}), self.root, fetch_redirect_response=False)
        current = EmployeeShift.objects.get(employee=new_master, closed_at__isnull=True)
        self.assertTrue(post(self.url, envelope, content_type="application/json").json()["deduplicated"])
        self.assertEqual(OfflineFieldEvent.objects.filter(event_id=original["id"]).count(), 1)
        current.refresh_from_db()
        self.assertIsNone(current.closed_at)

        self.grant = self.client.get(self.url, {"protocol": PROTOCOL, "device_id": self.device}, **request).json()
        self.local = self.grant["snapshot"]["shift"]["local_shift_id"]
        self.now = timezone.now()
        placement = {
            **self.event("live.assign", 2, {"action": "assign", "truck_id": self.truck.pk,
                "excavator_id": self.exc.pk, "expected_assignment_state_id": 0}),
            "previous_event_id": original["id"], "server_shift_id": current.pk,
        }
        receipt = post(self.url, self.envelope(placement), content_type="application/json").json()
        self.assertEqual(receipt["status"], "applied", receipt)
        self.assertEqual(receipt["server_shift_id"], current.pk)

    def test_already_closed_shift_keeps_its_server_closing_time(self):
        shift, event = self.previous_close()
        body = self.envelope(event)
        closed_at = timezone.now()
        EmployeeShift.objects.filter(pk=shift.pk).update(closed_at=closed_at)
        self.reissue_previous_pin()
        response = Client().post(self.url, body, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reconciliation"], "already_closed")
        self.assertNotIn("snapshot", response.json())
        shift.refresh_from_db()
        self.assertEqual(shift.closed_at, closed_at)

    def test_revoked_grant_does_not_authorize_later_or_unrelated_actions(self):
        shift, event = self.previous_close()
        self.reissue_previous_pin()
        for change in (
            {"occurred_at": (timezone.now() + timedelta(seconds=1)).isoformat()},
            {"type": "draft.save"},
            {"server_shift_id": shift.pk + 1},
            {"local_shift_id": str(uuid4())},
            {"actor_id": self.employee.pk + 1},
        ):
            with self.subTest(change=change):
                result = self.post({**event, **change})
                self.assertEqual(result["code"], "access_revoked", result)
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertFalse(OfflineFieldEvent.objects.filter(event_id=event["id"]).exists())

    def test_revoked_grant_needs_a_dated_change_to_close_an_open_shift(self):
        shift, event = self.previous_close()
        EmployeeAccess.objects.filter(pk=self.access.pk).update(access_code="593417")
        self.assertEqual(self.post(event)["code"], "access_revoked")
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)



class MasterFieldV2Tests(MasterFieldV2Fixture, TestCase):
    def test_snapshot_batches_open_trip_references(self):
        from unittest.mock import patch

        from trips.models import Trip, TripStatus
        from . import field_commands

        with patch.object(field_commands, "actual_cards", return_value={}):
            with self.assertNumQueries(3):
                initial = field_commands.enrich_snapshot(self.access, {"server_version": 1})
        self.assertEqual(initial["refs"]["worker_shifts"], [])

        equipment = [self.exc, self.truck] + [
            Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number=str(100 + index))
            for index in range(10)
        ]
        for index, machine in enumerate(equipment):
            worker = Employee.objects.create(full_name=f"Работник {index}", status=Employee.Status.ACTIVE)
            EmployeeShift.objects.create(
                employee=worker,
                workplace_code="excavator" if machine == self.exc else "driver",
                equipment=machine,
                shift_type="day",
                opened_at=self.now,
            )
        rock = RockType.objects.create(name="Руда для сверки")
        point = DumpPoint.objects.create(name="Точка для сверки")

        def trip(truck, status):
            return Trip.objects.create(
                truck=truck,
                excavator=self.exc,
                rock_type=rock,
                dump_point=point,
                loaded_at=self.now,
                volume_m3="47",
                tonnage="117.5",
                status=status,
            )

        first = trip(self.truck, TripStatus.LOADED_WAITING_UNLOAD)
        second = trip(equipment[2], TripStatus.ACTIVE)
        trip(self.truck, TripStatus.COMPLETED)
        with patch.object(field_commands, "actual_cards", return_value={}):
            with self.assertNumQueries(4):
                snapshot = field_commands.enrich_snapshot(self.access, {"server_version": 1})
        expected = {machine.pk: [] for machine in equipment}
        expected[self.exc.pk] = [first.pk, second.pk]
        expected[self.truck.pk] = [first.pk]
        expected[equipment[2].pk] = [second.pk]
        self.assertEqual(
            {ref["equipment_id"]: ref["open_trip_ids"] for ref in snapshot["refs"]["worker_shifts"]},
            expected,
        )

    def test_owner_signed_open_and_close_ignore_different_role_history(self):
        admin_role, _ = Role.objects.get_or_create(code="admin", defaults={"name": "Администратор"})
        EmployeeAccess.objects.create(
            employee=self.employee, role=admin_role, access_code="221133",
            status=EmployeeAccess.Status.ACTIVATED,
        )
        with allow_protected_card_write():
            Employee.objects.filter(pk=self.employee.pk).update(
                is_protected=True, allow_parallel_role_shifts=True,
            )
        EmployeeShift.objects.create(
            employee=self.employee, opened_by=self.employee, workplace_code="dispatcher",
            shift_type="day", opened_at=self.now - timedelta(minutes=3),
            closed_at=self.now + timedelta(seconds=3),
        )
        other = EmployeeShift.objects.create(
            employee=self.employee, opened_by=self.employee, workplace_code="excavator_operator",
            shift_type="day", opened_at=self.now + timedelta(seconds=4), equipment=self.exc,
        )
        opened = self.open()
        self.assertTrue(self.post(opened)["deduplicated"])
        close = self.post(self.event("shift.close", 2))
        self.assertEqual(close["status"], "applied", close)
        master = EmployeeShift.objects.get(employee=self.employee, workplace_code="mining_master")
        self.assertTrue(master.parallel_role_slot)
        self.assertIsNotNone(master.closed_at)
        other.refresh_from_db()
        self.assertIsNone(other.closed_at)

    def test_pinned_registration_and_no_unsigned_downgrade(self):
        self.assertEqual(self.grant["protocol"], PROTOCOL)
        self.assertTrue(self.grant["grant_until"])
        self.assertTrue(self.grant["snapshot"]["cards"])
        self.assertEqual(self.enroll(self.signer).status_code, 200)
        self.assertEqual(self.enroll(ec.generate_private_key(ec.SECP256R1())).status_code, 409)
        self.assertEqual(OfflineFieldEvent.objects.filter(event_type=ENROLLMENT).count(), 1)
        e = self.event("shift.open", 1)
        e["format_version"] = 1
        r = self.client.post(
            self.url, {"event": e, "ticket": self.grant["ticket"]}, content_type="application/json"
        )
        self.assertEqual(r.status_code, 403)
        self.assertFalse(EmployeeShift.objects.exists())

    def test_tamper_and_device_key_mismatch_do_not_change_business_state(self):
        e = self.event("shift.open", 1)
        body = self.envelope(e)
        body["event"]["occurred_at"] = timezone.now().isoformat()
        self.assertEqual(
            self.client.post(self.url, body, content_type="application/json").status_code, 400
        )
        self.signer = ec.generate_private_key(ec.SECP256R1())
        body = self.envelope(e)
        self.assertEqual(
            self.client.post(self.url, body, content_type="application/json").status_code, 403
        )
        self.assertFalse(EmployeeShift.objects.exists())

    def test_fifo_retry_and_signed_conflict_resolution(self):
        opened = self.open()
        close = self.event("shift.close", 3)
        self.assertEqual(self.post(close)["code"], "previous_event_required")
        bad = self.event(
            "live.assign",
            2,
            {
                "action": "assign",
                "truck_id": self.truck.pk,
                "excavator_id": self.exc.pk,
                "expected_assignment_state_id": 456,
            },
        )
        r = self.post(bad)
        self.assertEqual(r["status"], "conflict", r)
        resolution = self.event(
            "conflict.resolve", 4, {"decision": "accept_server", "event_id": bad["id"]}
        )
        r = self.post(resolution)
        self.assertEqual(r["status"], "applied", r)
        self.assertEqual(r["resolved_event_id"], bad["id"])
        self.assertEqual(self.post(close)["status"], "applied")
        self.assertEqual(EmployeeShift.objects.get().closed_at, self.now + timedelta(seconds=3))
        self.assertTrue(self.post(opened)["deduplicated"])
        self.assertFalse(HaulAssignment.objects.exists())

    def test_assign_release_and_no_duplicate_after_lost_ack(self):
        first = self.open()
        e = self.event(
            "live.assign",
            2,
            {
                "action": "assign",
                "truck_id": self.truck.pk,
                "excavator_id": self.exc.pk,
                "expected_assignment_state_id": 0,
            },
            deps=[first["id"]],
        )
        r = self.post(e)
        self.assertEqual(r["status"], "applied", r.get("message"))
        assignment = HaulAssignment.objects.get(truck=self.truck)
        self.assertEqual(assignment.assigned_at, self.now + timedelta(seconds=2))
        self.assertTrue(self.post(e)["deduplicated"])
        r = self.post(
            self.event(
                "live.assign",
                3,
                {
                    "action": "release",
                    "truck_id": self.truck.pk,
                    "expected_assignment_state_id": assignment.pk,
                },
                deps=[e["id"]],
            )
        )
        self.assertEqual(r["status"], "applied", r.get("message"))
        receipt = OfflineFieldEvent.objects.get(event_id=e["id"])
        self.assertIn("signature", receipt.context_snapshot)
        self.assertLess(receipt.occurred_at, receipt.received_at)

    def test_final_assignment_conflict_advances_delivery_but_not_its_business_dependency(self):
        from .field_signing import registration
        from .services import schedule_haul_assignment

        self.assertEqual(self.grant["snapshot"]["queue_order_version"], 1)
        opened = self.open()
        shift_id = EmployeeShift.objects.get().pk
        second_truck = Equipment.objects.create(
            equipment_type=self.truck.equipment_type, garage_number="32"
        )
        other_excavator = Equipment.objects.create(
            equipment_type=self.exc.equipment_type, garage_number="2"
        )
        first = {
            **self.event("live.assign", 2, {
                "action": "assign", "truck_id": self.truck.pk, "excavator_id": self.exc.pk,
                "expected_assignment_state_id": 0,
            }),
            "previous_event_id": opened["id"],
        }
        independent = {
            **self.event("live.assign", 3, {
                "action": "assign", "truck_id": second_truck.pk, "excavator_id": self.exc.pk,
                "expected_assignment_state_id": 0,
            }),
            "previous_event_id": first["id"],
        }
        dependent = {
            **self.event("live.assign", 4, {
                "action": "release", "truck_id": self.truck.pk, "expected_assignment_state_id": 0,
            }, deps=[first["id"]]),
            "previous_event_id": independent["id"],
        }
        schedule_haul_assignment(
            truck=self.truck, excavator=other_excavator, assigned_by=self.employee,
            now=self.now + timedelta(seconds=1), expected_state_id=0,
        )
        self.assertEqual(self.post(independent)["code"], "previous_event_required")
        first_envelope = self.envelope(first)
        rejected = self.client.post(self.url, first_envelope, content_type="application/json").json()
        self.assertEqual((rejected["status"], rejected["code"], rejected["final"]),
                         ("conflict", "state_conflict", True))
        replay = self.client.post(self.url, first_envelope, content_type="application/json").json()
        self.assertTrue(replay["deduplicated"])
        self.assertEqual((replay["status"], replay["code"], replay["final"]),
                         (rejected["status"], rejected["code"], rejected["final"]))
        self.assertEqual(self.post(independent)["status"], "applied")
        repeat = self.post(independent)
        self.assertEqual(repeat["status"], "applied")
        self.assertTrue(repeat["deduplicated"])
        blocked = self.post(dependent)
        self.assertEqual((blocked["code"], blocked["final"]), ("dependency_rejected", True))
        self.assertEqual(registration(self.device).result_payload["contiguous_sequence"], 4)
        self.assertEqual(HaulAssignment.objects.filter(truck=second_truck).count(), 1)
        self.assertEqual(HaulAssignment.objects.get(truck=second_truck).assigned_at,
                         self.now + timedelta(seconds=3))
        self.assertEqual(HaulAssignment.objects.get(truck=self.truck).excavator_id, other_excavator.pk)
        original = OfflineFieldEvent.objects.get(event_id=first["id"])
        self.assertEqual(original.context_snapshot["signed_bytes"], first_envelope["signed_bytes"])
        self.assertEqual(original.context_snapshot["signature"], first_envelope["signature"])
        self.assertFalse(EmployeeShift.objects.filter(pk=shift_id, closed_at__isnull=False).exists())

    def test_card_changes_preserve_concurrent_fields(self):
        self.open()
        rock = RockType.objects.create(name="Руда")
        point = DumpPoint.objects.create(name="Пункт")
        p = {
            "category": "complex",
            "equipment_id": self.exc.pk,
            "loading_horizon": "120",
            "loading_block": "17",
            "rock_type_id": rock.pk,
            "destinations": [{"dump_point_id": point.pk, "transport_distance_km": "2.50"}],
        }
        base = {
            "loading_horizon": "",
            "loading_block": "",
            "rock_type_id": None,
            "destinations": [],
        }
        r = self.post(self.event("card.settings", 2, p, base))
        self.assertEqual(r["status"], "applied", r.get("message"))
        self.assertEqual(ExcavatorPlacement.objects.get(excavator=self.exc).loading_block, "17")
        r = self.post(self.event("card.settings", 3, {**p, "loading_block": "18"}, base))
        self.assertEqual(r["code"], "settings_changed")
        self.assertEqual(ExcavatorPlacement.objects.get(excavator=self.exc).loading_block, "17")

    def test_rejected_offline_open_reports_the_occupied_master_shift(self):
        other = Employee.objects.create(full_name="Другой мастер")
        occupied = EmployeeShift.objects.create(
            employee=other, opened_by=other, workplace_code="mining_master",
            shift_type="day", opened_at=self.now - timedelta(minutes=10),
        )
        opening = self.event("shift.open", 1)
        result = self.post(opening)
        self.assertEqual(result["code"], "shift_occupied")
        self.assertFalse(result["snapshot"]["shift"]["is_open"])
        self.assertEqual(result["snapshot"]["blocking_shift"], {"server_id": occupied.pk})

        gate = self.client.get(self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": 1}).json()
        request = self.event("snapshot.read", 2)
        request.update(occurred_at=gate["server_time"], challenge=gate["challenge"])
        snapshot = self.client.post(
            self.url, {**self.envelope(request), "op": "snapshot"},
            content_type="application/json",
        ).json()["snapshot"]
        self.assertEqual(snapshot["blocking_shift"], {"server_id": occupied.pk})
        self.assertEqual(EmployeeShift.objects.filter(closed_at__isnull=True).count(), 1)
        self.assertEqual(
            OfflineFieldEvent.objects.get(event_id=opening["id"]).error_code,
            "shift_occupied",
        )

    def test_snapshot_and_ack_under_other_master_session(self):
        self.open()
        person = Employee.objects.create(
            full_name="Мастер два", phone="+79991110000", status=Employee.Status.ACTIVE
        )
        access = EmployeeAccess.objects.create(
            employee=person,
            role=self.role,
            access_code="112244",
            status=EmployeeAccess.Status.ACTIVATED,
        )
        self.login(access)
        r = self.post(self.event("shift.close", 2))
        self.assertEqual(r["status"], "applied", r)
        self.assertEqual(r["snapshot"]["actor"]["id"], self.employee.pk)
        live = self.client.get(self.url, {"device_id": self.device, "protocol": PROTOCOL}).json()
        self.assertEqual(live["snapshot"]["actor"]["id"], person.pk)
        self.assertFalse(EmployeeShift.objects.filter(employee=person).exists())

    def test_group_move_disband_and_chained_local_tokens(self):
        first = self.open()
        add = self.event(
            "live.move",
            2,
            {"excavator_id": self.exc.pk, "expected_zone": "inactive", "zone": "active"},
            deps=[first["id"]],
        )
        result = self.post(add)
        self.assertEqual(result["status"], "applied", result.get("message"))
        assign = self.event(
            "live.assign",
            3,
            {
                "action": "assign",
                "truck_id": self.truck.pk,
                "excavator_id": self.exc.pk,
                "expected_assignment_state_id": 0,
            },
            deps=[add["id"]],
        )
        self.assertEqual(self.post(assign)["status"], "applied")
        token = HaulAssignment.objects.get(truck=self.truck).pk
        base = {"excavators": [{"excavator_id": self.exc.pk, "truck_ids": [self.truck.pk]}]}
        disband = self.event(
            "live.move",
            4,
            {
                "excavator_id": self.exc.pk,
                "expected_zone": "active",
                "zone": "inactive",
                "expected_assignment_states": {str(self.truck.pk): 0},
            },
            base=base,
            deps=[assign["id"]],
        )
        r = self.post(disband)
        self.assertEqual(r["status"], "applied", r.get("message"))
        self.assertEqual(ExcavatorPlacement.objects.get(excavator=self.exc).zone, "inactive")
        self.assertNotEqual(r["snapshot"]["live_tokens"]["trucks"][str(self.truck.pk)]["id"], token)
        self.assertTrue(self.post(disband)["deduplicated"])

    def test_downtime_closes_at_device_time_with_one_receipt(self):
        from downtimes.models import DowntimeEvent, DowntimeReason

        self.open()
        reason = DowntimeReason.objects.create(
            name="Причина QA v2", equipment_type=self.truck.equipment_type
        )
        down = DowntimeEvent.objects.create(
            equipment=self.truck, reason=reason, started_at=self.now - timedelta(minutes=1)
        )
        e = self.event(
            "downtime.close", 2, {"downtime_id": down.pk}, base={"equipment_id": self.truck.pk}
        )
        r = self.post(e)
        self.assertEqual(r["status"], "applied", r.get("message"))
        down.refresh_from_db()
        self.assertEqual(down.ended_at, self.now + timedelta(seconds=2))
        self.assertEqual(self.post(e)["snapshot"]["actor"]["id"], self.employee.pk)

    def test_trip_cancel_and_complete_timestamps(self):
        from trips.models import Trip, TripStatus

        self.open()
        worker = Employee.objects.create(full_name="Водитель", status=Employee.Status.ACTIVE)
        driver = EmployeeShift.objects.create(
            employee=worker,
            shift_type="day",
            workplace_code="driver",
            equipment=self.truck,
            opened_at=self.now - timedelta(minutes=2),
        )
        rock = RockType.objects.create(name="Руда")
        point = DumpPoint.objects.create(name="Пункт")

        def trip():
            return Trip.objects.create(
                excavator=self.exc,
                truck=self.truck,
                rock_type=rock,
                dump_point=point,
                assigned_dump_point=point,
                actual_dump_point=point,
                volume_m3="47",
                tonnage="117.5",
                loaded_at=self.now - timedelta(minutes=1),
                status=TripStatus.LOADED_WAITING_UNLOAD,
            )

        a = trip()
        e = self.event("trip.cancel", 2, {"trip_id": a.pk, "reason": "Ошибка назначения"})
        r = self.post(e)
        self.assertEqual(r["status"], "applied", r.get("message"))
        a.refresh_from_db()
        self.assertEqual(a.cancelled_at, self.now + timedelta(seconds=2))
        b = trip()
        r = self.post(
            self.event("trip.complete", 3, {"trip_id": b.pk, "reason": "Подтверждено водителем"})
        )
        self.assertEqual(r["status"], "applied", r.get("message"))
        b.refresh_from_db()
        self.assertEqual(b.completed_at, self.now + timedelta(seconds=3))
        event = self.event(
            "worker_shift.close",
            4,
            {"shift_id": driver.pk, "reason": "Смена окончена", "close_kind": "coordinated"},
            base={"open_trip_ids": [], "equipment_id": self.truck.pk, "employee_id": worker.pk},
        )
        r = self.post(event)
        self.assertEqual(r["status"], "applied", r.get("message"))
        driver.refresh_from_db()
        self.assertEqual(driver.closed_at, self.now + timedelta(seconds=4))

    def test_template_save_and_stale_edit(self):
        from reports.models import ReportTemplate
        from reports.views import VOLUME_REPORT_COLUMNS

        self.open()
        columns = list(VOLUME_REPORT_COLUMNS)[:2]
        data = {"name": "Полевой тест", "columns": columns, "is_active": "on", "group_by": ""}
        e = self.event("report.template_save", 2, data)
        r = self.post(e)
        self.assertEqual(r["status"], "applied", r.get("message"))
        obj = ReportTemplate.objects.get(name=data["name"])
        obj.name = "Серверная правка"
        obj.save()
        r = self.post(
            self.event(
                "report.template_save",
                3,
                {**data, "name": "Новая версия", "template_id": obj.pk},
                base={**data},
            )
        )
        self.assertEqual(r["code"], "template_changed")
        obj.refresh_from_db()
        self.assertEqual(obj.name, "Серверная правка")

    def test_predecessor_cannot_rebase_over_external_reassignment(self):
        from .services import schedule_haul_assignment

        self.open()
        first = self.event(
            "live.assign",
            2,
            {
                "action": "assign",
                "truck_id": self.truck.pk,
                "excavator_id": self.exc.pk,
                "expected_assignment_state_id": 0,
            },
        )
        self.assertEqual(self.post(first)["status"], "applied")
        current = HaulAssignment.objects.get(truck=self.truck)
        other = Equipment.objects.create(equipment_type=self.exc.equipment_type, garage_number="2")
        schedule_haul_assignment(
            truck=self.truck,
            excavator=other,
            assigned_by=self.employee,
            expected_state_id=current.pk,
        )
        base = {"excavators": [{"excavator_id": self.exc.pk, "truck_ids": [self.truck.pk]}]}
        second = self.event(
            "live.assign",
            3,
            {"action": "release", "truck_id": self.truck.pk, "expected_assignment_state_id": 0},
            base=base,
            deps=[first["id"]],
        )
        r = self.post(second)
        self.assertEqual(r["status"], "conflict")

    def test_manual_trip_correction_and_assignment_cancel(self):
        from references.models import EquipmentModel
        from trips.models import Trip
        from core.production_time import production_shift_context

        self.open()
        worker = Employee.objects.create(full_name="Водитель теста", status=Employee.Status.ACTIVE)
        EmployeeShift.objects.create(
            employee=worker,
            shift_type="day",
            workplace_code="driver",
            equipment=self.truck,
            opened_at=self.now - timedelta(minutes=4),
        )
        self.truck.model = EquipmentModel.objects.create(
            name="Тестовая модель",
            equipment_type=self.truck.equipment_type,
            body_volume_m3="44",
            payload_tons="100",
        )
        self.truck.save(update_fields=["model"])
        rock = RockType.objects.create(name="Руда QA", density="2.4", loosening_factor="1.2")
        point = DumpPoint.objects.create(name="Точка QA")
        a = self.event(
            "live.assign",
            2,
            {
                "action": "assign",
                "truck_id": self.truck.pk,
                "excavator_id": self.exc.pk,
                "expected_assignment_state_id": 0,
            },
        )
        self.assertEqual(self.post(a)["status"], "applied")
        job = self.event(
            "trip.manual",
            3,
            {
                "truck_id": self.truck.pk,
                "excavator_id": self.exc.pk,
                "dump_point_id": point.pk,
                "rock_type_id": rock.pk,
                "trips_count": 1,
                "reason": "Подтверждение водителя",
            },
            deps=[a["id"]],
        )
        r = self.post(job)
        self.assertEqual(r["status"], "applied", r.get("message"))
        trip = Trip.objects.get()
        self.assertEqual(trip.completed_at, self.now + timedelta(seconds=3))
        self.assertTrue(self.post(job)["deduplicated"])
        self.assertEqual(Trip.objects.count(), 1)
        span = production_shift_context(trip.completed_at)
        fields = (
            "volume_m3",
            "transport_distance_km",
            "loading_horizon",
            "loading_block",
            "downtime_text",
            "note",
            "rock_type_id",
            "actual_dump_point_id",
        )
        before = {k: str(getattr(trip, k) or "") for k in fields}
        correction = {
            **before,
            "trip_id": trip.pk,
            "shift_type": span.shift_type,
            "date": span.production_date.isoformat(),
            "note": "Уточнение по рации",
            "correction_reason": "Сверка",
        }
        event = self.event("report.trip_correct", 4, correction, base=before, deps=[job["id"]])
        r = self.post(event)
        self.assertEqual(r["status"], "applied", r.get("message"))
        trip.refresh_from_db()
        self.assertEqual(trip.note, "Уточнение по рации")
        assignment = HaulAssignment.objects.get(truck=self.truck)
        event = self.event(
            "assignment.cancel", 5, {"assignment_id": assignment.pk, "reason": "Проверка"}
        )
        r = self.post(event)
        self.assertEqual(r["status"], "applied", r.get("message"))
        assignment.refresh_from_db()
        self.assertEqual(assignment.ended_at, self.now + timedelta(seconds=5))

    def test_ack_replay_reports_latest_shift_without_switching_cookie(self):
        first = self.open()
        self.assertEqual(self.post(self.event("shift.close", 2))["status"], "applied")
        repeat = self.post(first)
        self.assertTrue(repeat["deduplicated"])
        self.assertFalse(repeat["snapshot"]["shift"]["is_open"])

    def test_foreign_key_cannot_resolve_another_device_or_actor_conflict(self):
        self.open()
        r = self.post(
            self.event(
                "conflict.resolve", 2, {"decision": "accept_server", "event_id": str(uuid4())}
            )
        )
        self.assertEqual(r["status"], "conflict")
        self.assertEqual(r["code"], "resolution_target")

    def test_signed_pull_without_cookie_requires_recent_single_use_server_nonce(self):
        from django.test import Client

        anonymous = Client(enforce_csrf_checks=True)
        gate = anonymous.get(
            self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}
        ).json()
        self.assertNotIn("snapshot", gate)
        self.assertTrue(gate["csrf_token"])
        actor = self.grant["snapshot"]["actor"]
        evt = {
            "format_version": 2,
            "id": str(uuid4()),
            "device_id": self.device,
            "type": "snapshot.read",
            "challenge": gate["challenge"],
            "occurred_at": gate["server_time"],
            "actor_id": actor["id"],
            "actor_access_id": actor["access_id"],
            "actor_key": actor["key"],
            "actor_generation": actor["generation"],
        }
        body = {**self.envelope(evt), "op": "snapshot"}
        refused = anonymous.post(self.url, body, content_type="application/json")
        self.assertEqual(refused.status_code, 403)
        ack = anonymous.post(
            self.url, body, content_type="application/json", HTTP_X_CSRFTOKEN=gate["csrf_token"]
        )
        self.assertEqual(ack.status_code, 200, ack.content[:200])
        self.assertEqual(ack.json()["snapshot"]["actor"]["id"], self.employee.pk)
        again = anonymous.post(
            self.url, body, content_type="application/json", HTTP_X_CSRFTOKEN=gate["csrf_token"]
        )
        self.assertEqual(again.json()["code"], "read_challenge_replayed")
        self.assertNotIn("snapshot", again.json())
        self.assertEqual(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).count(), 0)

    def test_queue_receipts_only_reads_original_records_for_this_employee_and_device(self):
        opened = self.open()
        missing_id, foreign_id = str(uuid4()), str(uuid4())
        original = OfflineFieldEvent.objects.get(event_id=opened["id"])
        OfflineFieldEvent.objects.create(
            event_id=foreign_id, event_type=original.event_type, actor=self.employee,
            access=self.access, role_code="mining_master", device_id=str(uuid4()),
            sequence=1, occurred_at=self.now, fingerprint="0" * 64,
            status=original.status, shift=original.shift,
        )

        def read_receipts(ids):
            gate = self.client.get(
                self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}
            ).json()
            event = {**self.event("queue_receipts.read", 2),
                "occurred_at": gate["server_time"], "challenge": gate["challenge"], "event_ids": ids}
            return self.client.post(
                self.url, {**self.envelope(event), "op": "queue_receipts"},
                content_type="application/json",
            )

        response = read_receipts([missing_id, opened["id"], foreign_id])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["contiguous_sequence"], 1)
        self.assertEqual(data["bound_shift"]["id"], original.shift_id)
        self.assertIsNone(data["bound_shift"]["closed_at"])
        self.assertEqual(
            [(row["id"], row["fingerprint"]) for row in data["receipts"]],
            [(opened["id"], original.fingerprint)],
        )
        self.assertEqual(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).count(), 2)
        self.assertIsNone(EmployeeShift.objects.get(pk=original.shift_id).closed_at)
        repeated = read_receipts([opened["id"], opened["id"]])
        self.assertEqual(repeated.status_code, 400)
        self.assertEqual(repeated.json()["code"], "invalid_queue_receipts")

    def test_archive_closed_queue_preserves_signed_records_without_replaying_them(self):
        opened = self.event("shift.open", 1)
        ack = self.post(opened)
        shift = EmployeeShift.objects.get(pk=ack["server_shift_id"])
        self.assertEqual(self.post(opened)["server_shift_id"], shift.pk)
        first = self.event("draft.save", 2, {"historical": "original"}, deps=[opened["id"]])
        second = self.event("live.assign", 3, {"truck_id": self.truck.pk}, deps=[first["id"]])

        def archive(events):
            originals = [
                {key: value for key, value in self.envelope(e).items() if key != "ticket"}
                for e in events
            ]
            gate = self.client.get(
                self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}
            ).json()
            e = {**self.event("archive_closed_queue.read", 4), "originals": originals,
                 "challenge": gate["challenge"], "occurred_at": gate["server_time"]}
            return self.client.post(
                self.url, {**self.envelope(e), "op": "archive_closed_queue"},
                content_type="application/json",
            )

        self.assertEqual(archive([first, second]).json()["code"], "archive_shift_active")
        shift.closed_at = timezone.now()
        shift.save(update_fields=["closed_at"])
        rejected = self.post(first)
        self.assertEqual(rejected["code"], "shift_closed")
        other_shift = EmployeeShift.objects.create(
            employee=self.employee, opened_by=self.employee, workplace_code="mining_master",
            shift_type="day", opened_at=shift.closed_at,
        )
        self.assertEqual(archive([second]).json()["code"], "archive_sequence_gap")
        foreign_shift = {**second, "local_shift_id": str(uuid4())}
        self.assertEqual(archive([first, foreign_shift]).json()["code"], "archive_scope_mismatch")
        self.assertEqual(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).count(), 2)

        response = archive([first, second])
        self.assertEqual(response.status_code, 200, response.content)
        receipts = response.json()["receipts"]
        self.assertEqual([(r["id"], r["code"], r["resolved"]) for r in receipts], [
            (first["id"], "shift_closed", True), (second["id"], "archived_closed_shift", True),
        ])
        repeated = archive([first, second])
        self.assertEqual(repeated.json()["receipts"], receipts)
        self.assertEqual(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).count(), 3)
        for source in (first, second):
            row = OfflineFieldEvent.objects.get(event_id=source["id"])
            self.assertEqual(row.payload, source["payload"])
            self.assertEqual(row.depends_on, source["depends_on"])
            self.assertEqual(row.context_snapshot["signed_bytes"], self.envelope(source)["signed_bytes"])
        self.assertFalse(HaulAssignment.objects.exists())
        self.assertIsNone(EmployeeShift.objects.get(pk=other_shift.pk).closed_at)
        self.assertEqual(EmployeeShift.objects.get(pk=shift.pk).closed_at, shift.closed_at)
        self.assertEqual(OfflineFieldEvent.objects.get(event_type=ENROLLMENT).result_payload["contiguous_sequence"], 3)

        self.grant = self.enroll(self.signer).json()
        self.local = self.grant["snapshot"]["shift"]["local_shift_id"]
        self.now = timezone.now()
        empty = {"excavators": []}
        new = self.event("draft.save", 4, empty, base=empty, deps=[second["id"]])
        self.assertEqual(self.post(new)["status"], "applied")
        self.assertEqual(OfflineFieldEvent.objects.get(event_id=new["id"]).shift_id, other_shift.pk)

    def test_late_local_close_requires_its_original_personal_grant_after_relogin(self):
        opened = self.open()
        shift = EmployeeShift.objects.get(pk=OfflineFieldEvent.objects.get(event_id=opened["id"]).shift_id)
        first = self.event("draft.save", 2, deps=[opened["id"]])
        shift.closed_at = timezone.now()
        shift.save(update_fields=["closed_at"])
        self.assertEqual(self.post(first)["code"], "shift_closed")
        self.login(self.access)
        middle = self.enroll(self.signer).json()
        self.grant = middle
        close = self.event("shift.close", 3, deps=[first["id"]])
        self.login(self.access)
        self.grant = self.enroll(self.signer).json()
        self.assertEqual(len({first["actor_generation"], close["actor_generation"],
                              self.grant["snapshot"]["actor"]["generation"]}), 3)
        current = EmployeeShift.objects.create(employee=self.employee, opened_by=self.employee,
            workplace_code="mining_master", shift_type="day", opened_at=shift.closed_at)
        def archive(original_grant):
            gate = self.client.get(self.url, {"device_id":self.device,"protocol":PROTOCOL,"challenge":"1"}).json()
            parts = [{k:v for k,v in self.envelope(e).items() if k in ("signed_bytes","signature")}
                     for e in (first, close)]
            if original_grant:
                parts[-1]["original_grant"] = original_grant
            req = {**self.event("archive_closed_queue.read", 4),"originals":parts,
                   "challenge":gate["challenge"],"occurred_at":gate["server_time"]}
            return self.client.post(self.url,{**self.envelope(req),"op":"archive_closed_queue"},
                content_type="application/json")
        self.assertEqual(archive(None).json()["code"], "archive_grant_missing")
        self.assertEqual(archive(self.grant["ticket"]).json()["code"], "generation_mismatch")
        self.assertEqual(archive(middle["ticket"]+"x").json()["code"], "ticket_invalid")
        self.assertFalse(OfflineFieldEvent.objects.filter(event_id=close["id"]).exists())
        result = archive(middle["ticket"])
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(archive(middle["ticket"]).json()["receipts"], result.json()["receipts"])
        self.assertTrue(result.json()["receipts"][-1]["resolved"])
        self.assertEqual(OfflineFieldEvent.objects.get(event_id=close["id"]).shift_id, shift.pk)
        self.assertIsNone(EmployeeShift.objects.get(pk=current.pk).closed_at)
        self.assertEqual(EmployeeShift.objects.get(pk=shift.pk).closed_at, shift.closed_at)

    def test_old_unbound_batch_with_terminal_close_and_new_assignment(self):
        from .field_sync import _server_local_shift_id
        old = self.local
        current = EmployeeShift.objects.create(employee=self.employee, opened_by=self.employee,
            workplace_code="mining_master", shift_type="day", opened_at=timezone.now())
        self.grant = self.enroll(self.signer).json()
        events = []
        for i in range(31):
            kind = "shift.close" if i == 30 else ("draft.save" if i < 9 else "live.assign")
            raw = self.event(kind, i + 1, deps=[events[-1]["id"]] if events else [])
            raw["occurred_at"] = (current.opened_at + timedelta(seconds=i-30)).isoformat()
            events.append(raw)
        head = events[0]
        # Admit a real conflict through the normal receive path, with no shift bound.
        self.assertEqual(self.post(head)["status"], "conflict")
        self.assertIsNone(OfflineFieldEvent.objects.get(event_id=head["id"]).shift_id)
        def archive(events, local=old):
            gate = self.client.get(self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}).json()
            parts = [{k:v for k,v in self.envelope(e).items() if k in ("signed_bytes","signature")} for e in events]
            req = {**self.event("archive_closed_queue.read", 32), "local_shift_id": local, "originals": parts,
                "challenge": gate["challenge"], "occurred_at": gate["server_time"]}
            return self.client.post(self.url, {**self.envelope(req), "op": "archive_closed_queue"},
                content_type="application/json")
        self.assertEqual(archive(events[:-1]).status_code, 400)
        self.assertEqual(archive([*events[:10], *events[11:]]).status_code, 400)
        wrong = {**events[-1], "depends_on": []}
        self.assertEqual(archive([*events[:-1], wrong]).status_code, 400)
        wrong = {**events[-1], "actor_id": self.employee.pk + 1}
        self.assertEqual(archive([*events[:-1], wrong]).status_code, 400)
        self.assertEqual(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).count(), 1)
        reply = archive(events)
        self.assertEqual(reply.status_code, 200, reply.content)
        receipts = reply.json()["receipts"]
        self.assertEqual([(r["id"],r["sequence"]) for r in receipts], [(r["id"],r["sequence"]) for r in events])
        self.assertTrue(all(r["resolved"] and r["shift_id"] is None for r in receipts))
        self.assertEqual(archive(events).json()["receipts"], receipts)
        self.assertEqual(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).count(), 31)
        self.assertFalse(HaulAssignment.objects.exists())
        self.assertIsNone(EmployeeShift.objects.get(pk=current.pk).closed_at)
        self.assertEqual(self.grant["snapshot"]["shift"]["local_shift_id"], _server_local_shift_id(self.device,current.pk))
        self.local = self.grant["snapshot"]["shift"]["local_shift_id"]
        self.now = timezone.now() - timedelta(seconds=31)
        new = self.event("draft.save", 32, {"excavators":[]}, base={"excavators":[]}, deps=[events[-1]["id"]])
        self.assertEqual(self.post(new)["status"], "applied")
        self.assertEqual(OfflineFieldEvent.objects.get(event_id=new["id"]).shift_id, current.pk)

    def test_old_ticket_can_replay_past_record_but_cannot_read_new_state(self):
        from django.core import signing
        from .field_sync import SALT

        proof = signing.loads(self.grant["ticket"], salt=SALT)
        proof["grant_from"] = (self.now - timedelta(hours=2)).isoformat()
        proof["grant_until"] = (timezone.now() - timedelta(seconds=2)).isoformat()
        self.grant["ticket"] = signing.dumps(proof, salt=SALT)
        r = self.post(self.event("shift.open", 1))
        self.assertEqual(r["status"], "applied")
        self.assertNotIn("snapshot", r)
        event = self.event("shift.close", 2)
        event["occurred_at"] = timezone.now().isoformat()
        r = self.post(event)
        self.assertEqual(r["status"], "auth")
        self.assertFalse(EmployeeShift.objects.get().closed_at)

    def test_signed_pull_cannot_exchange_owner_or_device(self):
        gate = self.client.get(
            self.url, {"device_id": str(uuid4()), "protocol": PROTOCOL, "challenge": "1"}
        ).json()
        evt = self.event("snapshot.read", 1)
        evt["occurred_at"] = gate["server_time"]
        evt["challenge"] = gate["challenge"]
        result = self.client.post(
            self.url, {**self.envelope(evt), "op": "snapshot"}, content_type="application/json"
        )
        self.assertEqual(result.json()["code"], "read_challenge_mismatch")
        self.assertNotIn("snapshot", result.json())
        gate = self.client.get(
            self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}
        ).json()
        evt["challenge"] = gate["challenge"]
        evt["actor_id"] = self.employee.pk + 1
        result = self.client.post(
            self.url, {**self.envelope(evt), "op": "snapshot"}, content_type="application/json"
        )
        self.assertEqual(result.json()["code"], "actor_mismatch")
        self.assertNotIn("snapshot", result.json())

    def test_signed_board_fragment_shows_free_bucket_and_keeps_the_primary_assignment(self):
        from django.test import Client
        from trips.models import FreeBucketAcceptance, FreeBucketAcceptanceStatus
        from .models import AssignmentStatus

        self.open()
        master_shift = EmployeeShift.objects.get(employee=self.employee, workplace_code="mining_master")
        source = Equipment.objects.create(equipment_type=self.exc.equipment_type, garage_number="8")
        for excavator in (source, self.exc):
            ExcavatorPlacement.objects.update_or_create(
                excavator=excavator, defaults={"zone": ExcavatorPlacement.Zone.ACTIVE}
            )
        assignment = HaulAssignment.objects.create(
            truck=self.truck, excavator=source, status=AssignmentStatus.ACCEPTED,
        )
        driver = Employee.objects.create(full_name="Водитель свободного ковша")
        driver_shift = EmployeeShift.objects.create(
            employee=driver, opened_by=driver, equipment=self.truck, workplace_code="driver",
            shift_type=master_shift.shift_type, opened_at=master_shift.opened_at,
        )
        acceptance = FreeBucketAcceptance.objects.create(
            client_acceptance_id=str(uuid4()), truck=self.truck, excavator=self.exc,
            occurred_at=timezone.now(), requested_by=driver, requesting_shift=driver_shift,
            primary_assignment=assignment,
            status=FreeBucketAcceptanceStatus.REQUESTED,
        )
        client = Client(enforce_csrf_checks=True)

        def read_board(shift_id):
            gate = client.get(self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}).json()
            event = self.event("board.read", 2)
            event.update(shift_id=shift_id, challenge=gate["challenge"], occurred_at=gate["server_time"])
            return client.post(
                self.url, {**self.envelope(event), "op": "board"},
                content_type="application/json", HTTP_X_CSRFTOKEN=gate["csrf_token"],
            )

        signed = read_board(master_shift.pk)
        self.assertEqual(signed.status_code, 200, signed.content[:500])
        self.assertEqual(signed["X-Operational-Fragment"], "operational-fragment-v1")
        self.assertEqual(signed.json()["screen"], "dispatcher")
        html = signed.json()["html"]
        self.assertIn("is-free-bucket-away", html)
        self.assertIn("is-free-bucket-temporary", html)
        self.assertIn("Ожидает приёма", html)
        self.assertNotIn("sessionid", client.cookies)
        self.assertEqual(read_board(master_shift.pk + 1).status_code, 403)
        assignment.refresh_from_db()
        self.assertEqual(assignment.excavator_id, source.pk)
        self.assertIsNone(assignment.ended_at)

        acceptance.status = FreeBucketAcceptanceStatus.CANCELLED
        acceptance.cancelled_at = timezone.now()
        acceptance.save(update_fields=["status", "cancelled_at"])
        after = read_board(master_shift.pk)
        self.assertEqual(after.status_code, 200, after.content[:500])
        self.assertNotIn("is-free-bucket-temporary", after.json()["html"])
        self.assertNotIn("is-free-bucket-away", after.json()["html"])
        master_shift.refresh_from_db()
        self.assertIsNone(master_shift.closed_at)

    def report_read(self, path, client=None, event_patch=None):
        client = client or self.client
        gate = client.get(
            self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}
        ).json()
        event = self.event("report.read", 1)
        event.update(path=path, occurred_at=gate["server_time"], challenge=gate["challenge"])
        event.update(event_patch or {})
        body = {**self.envelope(event), "op": "report"}
        token = {"HTTP_X_CSRFTOKEN": gate["csrf_token"]}
        response = client.post(self.url, body, content_type="application/json", **token)
        return response, body, token

    def portrait_read(self, client, **extra):
        gate = client.get(
            self.url,
            {
                "device_id": self.device,
                "protocol": PROTOCOL,
                "challenge": "1",
            },
        ).json()
        actor = self.grant["snapshot"]["actor"]
        event = {
            "id": str(uuid4()),
            "type": "portrait.read",
            "format_version": 2,
            "device_id": self.device,
            "actor_id": actor["id"],
            "actor_access_id": actor["access_id"],
            "actor_key": actor["key"],
            "actor_generation": actor["generation"],
            "occurred_at": gate["server_time"],
            "challenge": gate["challenge"],
            **extra,
        }
        body = {**self.envelope(event), "op": "portrait"}
        response = client.post(
            self.url, body, content_type="application/json", HTTP_X_CSRFTOKEN=gate["csrf_token"]
        )
        return response, body, gate["csrf_token"]

    def test_personal_portraits_follow_the_signed_owner_and_never_the_web_cookie(self):
        from io import BytesIO
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.core.files.base import ContentFile
        from django.test import Client
        from PIL import Image

        other = Employee.objects.create(
            full_name="Другой мастер", phone="+79991234568", status=Employee.Status.ACTIVE
        )
        other_access = EmployeeAccess.objects.create(
            employee=other,
            role=self.role,
            access_code="333333",
            status=EmployeeAccess.Status.ACTIVATED,
        )
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            for employee, color in [(self.employee, "red"), (other, "blue")]:
                source = BytesIO()
                Image.new("RGB", (320, 80), color).save(source, format="PNG")
                employee.photo.save("profile.png", ContentFile(source.getvalue()))
            with patch.object(
                self.employee.photo.storage,
                "open",
                side_effect=AssertionError("snapshot read the file"),
            ):
                snapshot = self.client.get(
                    self.url, {"device_id": self.device, "protocol": PROTOCOL}
                ).json()["snapshot"]
            version = snapshot["portrait_revision"]
            self.assertRegex(version, "^[0-9a-f]{64}$")
            self.login(other_access)
            # The normal browser session is B's. The signed portrait request is for A.
            red, body, csrf = self.portrait_read(self.client)
            self.assertEqual(red.status_code, 200)
            self.assertIn("no-store", red["Cache-Control"])
            picture = red.json()["portrait"]
            self.assertEqual(
                (picture["employee_id"], picture["access_id"], picture["revision"]),
                (self.employee.pk, self.access.pk, version),
            )
            self.assertTrue(picture["data"].startswith("data:image/jpeg;base64,"))
            red_bytes = base64.b64decode(picture["data"].split(",")[1], validate=True)
            self.assertLessEqual(len(red_bytes), 64 * 1024)
            with Image.open(BytesIO(red_bytes)) as photo:
                self.assertEqual(photo.size, (160, 40))
                self.assertGreater(photo.getpixel((0, 0))[0], 245)
            again = self.client.post(
                self.url, body, content_type="application/json", HTTP_X_CSRFTOKEN=csrf
            )
            self.assertEqual(again.json()["code"], "read_challenge_replayed")
            self.grant = self.enroll(self.signer).json()
            blue, _, _ = self.portrait_read(Client(enforce_csrf_checks=True))
            self.assertEqual(blue.status_code, 200)
            picture = blue.json()["portrait"]
            self.assertEqual(
                (picture["employee_id"], picture["access_id"]), (other.pk, other_access.pk)
            )
            self.assertNotEqual(picture["revision"], version)
            with Image.open(BytesIO(base64.b64decode(picture["data"].split(",")[1]))) as photo:
                self.assertGreater(photo.getpixel((0, 0))[2], 245)
            self.assertFalse(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).exists())

    def test_portrait_deletion_storage_failure_and_replacement_are_distinct(self):
        from io import BytesIO
        from tempfile import TemporaryDirectory

        from django.core.files.base import ContentFile
        from django.test import Client
        from PIL import Image

        no_cookie = Client(enforce_csrf_checks=True)
        self.assertEqual(self.grant["snapshot"]["portrait_revision"], "")
        no_photo, _, _ = self.portrait_read(no_cookie)
        self.assertEqual(
            no_photo.json()["portrait"],
            {
                "employee_id": self.employee.pk,
                "access_id": self.access.pk,
                "data": None,
                "revision": "",
            },
        )
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            self.employee.photo.save("bad.png", ContentFile(b"truncated picture"))
            old = self.client.get(
                self.url, {"device_id": self.device, "protocol": PROTOCOL}
            ).json()["snapshot"]["portrait_revision"]
            for attempt in range(2):
                if attempt:
                    self.employee.photo.storage.delete(self.employee.photo.name)
                failure, _, _ = self.portrait_read(no_cookie)
                self.assertEqual((failure.status_code, failure.json()["status"]), (503, "retry"))
                self.assertNotIn("portrait", failure.json())
            source = BytesIO()
            Image.new("RGB", (20, 20)).save(source, "PNG")
            # A saved replacement may reuse the filename of a removed file.
            self.employee.photo.save("bad.png", ContentFile(source.getvalue()))
            replacement, _, _ = self.portrait_read(no_cookie)
            self.assertNotEqual(replacement.json()["portrait"]["revision"], old)
            self.employee.photo.delete(save=True)
            gone, _, _ = self.portrait_read(no_cookie)
            self.assertEqual(
                (gone.json()["portrait"]["revision"], gone.json()["portrait"]["data"]), ("", None)
            )

    def test_portrait_revision_is_stable_during_normal_shift_login_and_polling(self):
        self.employee.photo = "employee_photos/stable.jpg"
        self.employee.save(update_fields=["photo", "updated_at"])

        def current_revision():
            return self.client.get(
                self.url, {"device_id": self.device, "protocol": PROTOCOL}
            ).json()["snapshot"]["portrait_revision"]

        initial = current_revision()
        self.assertTrue(initial)
        self.open()
        heartbeat = self.client.post("/session-heartbeat/", {"path": "/mining-master/tablet/"})
        self.assertEqual(heartbeat.status_code, 204)
        self.assertEqual(current_revision(), initial)
        self.assertEqual(self.post(self.event("shift.close", 2))["status"], "applied")
        self.assertEqual(current_revision(), initial)
        login = self.client.post(
            "/mining-master/tablet/login/",
            {"phone": self.employee.phone, "access_code": "111222", "intent": "login"},
        )
        self.assertEqual(login.status_code, 302)
        self.assertEqual(current_revision(), initial)

    def test_portrait_requires_own_current_access_and_cannot_select_another_file(self):
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        wrong_id, _, _ = self.portrait_read(client, actor_id=self.employee.pk + 1)
        self.assertEqual(wrong_id.json()["code"], "actor_mismatch")
        for field in [
            {"path": "/media/employee_photos/other.jpeg"},
            {"url": "https://example.invalid"},
            {"employee_id": self.employee.pk + 1},
        ]:
            with self.subTest(field=field):
                result, _, _ = self.portrait_read(client, **field)
                self.assertEqual(
                    (result.status_code, result.json()["code"]), (400, "invalid_portrait_request")
                )
                self.assertNotIn("portrait", result.json())
        self.access.status = EmployeeAccess.Status.BLOCKED
        self.access.save(update_fields=["status"])
        blocked, _, _ = self.portrait_read(client)
        self.assertEqual((blocked.status_code, blocked.json()["code"]), (403, "access_revoked"))
        self.assertNotIn("portrait", blocked.json())

    def test_read_original_report_period_and_export_after_session_loss(self):
        from io import BytesIO
        from django.test import Client
        from openpyxl import load_workbook

        client = Client(enforce_csrf_checks=True)
        path = "/mining-master/tablet/dispatcher/shift-reports/trucks/"
        filters = "?date=2026-10-17&shift_type=night"
        html, body, headers = self.report_read(path + filters, client)
        self.assertEqual(html.status_code, 200, html.content[:240])
        self.assertEqual(html["X-Copper-Report-Read"], "1")
        self.assertContains(html, "2026-10-17")
        self.assertContains(html, "/mining-master/tablet/")
        self.assertNotIn("sessionid", client.cookies)
        again = client.post(self.url, body, content_type="application/json", **headers)
        self.assertEqual(again.json()["code"], "read_challenge_replayed")
        xlsx, _, _ = self.report_read(path + "export/" + filters, client)
        self.assertEqual(xlsx.status_code, 200, xlsx.content[:200])
        self.assertIn("2026-10-17_night.xlsx", xlsx["Content-Disposition"])
        self.assertTrue(load_workbook(BytesIO(xlsx.content), read_only=True).sheetnames)
        self.assertEqual(OfflineFieldEvent.objects.exclude(event_type=ENROLLMENT).count(), 0)

    def test_report_cookie_does_not_switch_signed_employee_or_privileges(self):
        from io import BytesIO
        from django.test import Client
        from openpyxl import load_workbook

        other = Employee.objects.create(
            full_name="Чужая сессия", phone="+79994445566", status=Employee.Status.ACTIVE
        )
        access = EmployeeAccess.objects.create(
            employee=other,
            role=self.role,
            status=EmployeeAccess.Status.ACTIVATED,
            access_code="998877",
        )
        self.login(access)
        path = "/mining-master/tablet/reports/volume/export/"
        response, _, _ = self.report_read(path)
        self.assertEqual(response.status_code, 200, response.content[:200])
        rows = list(load_workbook(BytesIO(response.content), read_only=True).active.values)
        self.assertIn(self.employee.full_name, [cell for row in rows for cell in row])
        self.assertNotIn(other.full_name, [cell for row in rows for cell in row])
        self.assertEqual(self.client.session["employee_access_id"], access.pk)
        resp, _, _ = self.report_read(path, Client(), {"actor_id": other.pk})
        self.assertEqual(resp.json()["code"], "actor_mismatch")
        self.access.status = EmployeeAccess.Status.BLOCKED
        self.access.save(update_fields=["status"])
        resp, _, _ = self.report_read(path)
        self.assertEqual(resp.json()["code"], "access_revoked")

    def test_report_allowlist_scope_and_limits(self):
        from unittest.mock import patch

        path = "/mining-master/tablet/dispatcher/shift-log/"
        for wrong in (
            "/admin/",
            "//example.com" + path,
            path + "#x",
            path.replace("shift-log/", "shift-log/../transport/"),
            "/mining-master/tablet/logout/",
            "/mining-master/tablet/field-sync/",
        ):
            with self.subTest(wrong=wrong):
                result, _, _ = self.report_read(wrong)
                self.assertEqual(result.json()["code"], "report_not_allowed")
        for wrong in (
            "?next=/admin/",
            "?date=2026-99-99",
            "?template=NaN",
            "?status=a%0D%0Ab",
            "?_operational_fragment=dispatcher-shift-report",
            "?" + "&".join(["date="] * 49),
        ):
            with self.subTest(wrong=wrong):
                result, _, _ = self.report_read(path + wrong)
                self.assertEqual(result.json()["code"], "report_filters_invalid")
        result, _, _ = self.report_read(path, event_patch={"type": "snapshot.read"})
        self.assertEqual(result.json()["code"], "invalid_read_request")
        with patch("assignments.field_reports.MAX_REPORT_BYTES", 16):
            result, _, _ = self.report_read(path)
        self.assertEqual(result.status_code, 413)
        self.assertEqual(result.json()["code"], "report_too_large")

    def test_signed_truck_card_follows_master_period_across_complexes(self):
        from downtimes.models import DowntimeEvent, DowntimeReason
        from trips.models import Trip, TripStatus
        from .field_commands import actual_cards

        self.open()
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        other_excavator = Equipment.objects.create(
            equipment_type=self.exc.equipment_type, garage_number="5",
        )
        assignment = HaulAssignment.objects.create(
            truck=self.truck, excavator=self.exc, status=AssignmentStatus.ACCEPTED,
        )
        planned = DumpPoint.objects.create(name="Отвал 60")
        actual = DumpPoint.objects.create(name="Северный склад")
        rock = RockType.objects.create(name="Порода тест", density="2.6")

        def loaded(excavator, minutes, **extra):
            return Trip.objects.create(
                truck=self.truck, excavator=excavator, dump_point=planned, assigned_dump_point=planned,
                rock_type=rock, loaded_at=shift.opened_at + timedelta(minutes=minutes), **extra,
            )

        for excavator, minutes, destination in ((self.exc, 4, planned), (other_excavator, 5, actual)):
            loaded(
                excavator, minutes, status=TripStatus.COMPLETED, actual_dump_point=destination,
                completed_at=shift.opened_at + timedelta(minutes=minutes + 2),
            )
        loaded(
            other_excavator, -10, status=TripStatus.COMPLETED, actual_dump_point=actual,
            completed_at=shift.opened_at - timedelta(minutes=5),
        )
        loaded(other_excavator, 7, status=TripStatus.LOADED_WAITING_UNLOAD)
        reason = DowntimeReason.objects.create(name="Ремонт ходовой тестового самосвала")
        for minutes_from, minutes_to in ((1, 21), (16, 61)):
            DowntimeEvent.objects.create(
                equipment=self.truck, reason=reason,
                started_at=shift.opened_at + timedelta(minutes=minutes_from),
                ended_at=shift.opened_at + timedelta(minutes=minutes_to),
            )
        with patch("trips.views.timezone.now", return_value=shift.opened_at + timedelta(minutes=70)):
            client = Client(enforce_csrf_checks=True)
            root = "/mining-master/tablet/dispatcher/control/card/"
            path = f"{root}equipment/{self.truck.pk}/"
            result, _, _ = self.report_read(path, client=client)
            self.assertEqual(result.status_code, 200, result.content[:1200])
            self.assertEqual(result["X-Copper-Report-Read"], "1")
            report = result.json()["card"]["shift_report"]["truck_shift"]
            self.assertTrue(report["master_period"])
            self.assertEqual(report["completed_count"], 2)
            self.assertCountEqual(report["destinations"], [
                {"label": planned.name, "count": 1}, {"label": actual.name, "count": 1},
            ])
            self.assertEqual(report["trips"][0]["status_code"], TripStatus.LOADED_WAITING_UNLOAD)
            self.assertEqual(len(report["trips"]), 3)
            self.assertEqual(report["downtimes"]["total"], "1 ч")

            assignment.excavator = other_excavator
            assignment.save(update_fields=["excavator"])
            moved, _, _ = self.report_read(path, client=client)
            self.assertEqual(moved.status_code, 200)
            self.assertEqual(moved.json()["card"]["shift_report"]["truck_shift"], report)

            bulk = actual_cards(self.access, 1)[f"equipment:{self.truck.pk}"]["card"]
            self.assertNotIn("truck_shift", bulk["shift_report"])
            for denied in (
                path + "?state_version=100",
                f"{root}equipment/{self.exc.pk}/",
                f"{root}complex/{self.exc.pk}/",
            ):
                with self.subTest(path=denied):
                    result, _, _ = self.report_read(denied, client=client)
                    self.assertEqual(result.json()["code"], "report_not_allowed")

        shift.closed_at = timezone.now()
        shift.save(update_fields=["closed_at"])
        result, _, _ = self.report_read(path, client=client)
        self.assertEqual(result.json()["code"], "report_not_allowed")

    def test_report_whitelist_matches_original_tablet_permissions(self):
        from django.urls import reverse
        from .tablet_urls import REPORT_NAMES

        for name in sorted(REPORT_NAMES):
            with self.subTest(name=name):
                url = reverse("mining_master_tablet_" + name) + "?date=2026-10-17"
                original = self.client.get(url)
                signed, _, _ = self.report_read(url)
                if original.status_code == 200:
                    self.assertEqual(signed.status_code, 200, signed.content[:200])
                    self.assertEqual(signed["Content-Type"], original["Content-Type"])
                else:
                    self.assertEqual(signed.status_code, 403, signed.content[:200])
                    self.assertEqual(signed.json()["code"], "report_not_allowed")


class MasterFieldSnapshotTransactionTests(MasterFieldV2Fixture, TransactionTestCase):
    def read_signed_snapshot(self):
        client = Client(enforce_csrf_checks=True)
        gate = client.get(
            self.url, {"device_id": self.device, "protocol": PROTOCOL, "challenge": "1"}
        ).json()
        event = self.event("snapshot.read", 2)
        event.update(challenge=gate["challenge"], occurred_at=gate["server_time"])
        return client.post(
            self.url,
            {**self.envelope(event), "op": "snapshot"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=gate["csrf_token"],
        )

    @skipUnlessDBFeature("has_select_for_update")
    def test_signed_snapshot_assignments_and_cards_match_its_version_during_transfer(self):
        from . import field_sync

        self.open()
        destination = Equipment.objects.create(
            equipment_type=self.exc.equipment_type, garage_number="2"
        )
        for excavator in (self.exc, destination):
            ExcavatorPlacement.objects.create(excavator=excavator, zone=ExcavatorPlacement.Zone.ACTIVE)
        assignment = HaulAssignment.objects.create(
            truck=self.truck, excavator=self.exc, status=AssignmentStatus.ACCEPTED
        )
        reached_transfer_boundary = Event()
        transfer_committed = Event()
        read_live_state = field_sync._live_state

        def read_assignments():
            rows = read_live_state()
            reached_transfer_boundary.set()
            self.assertTrue(transfer_committed.wait(10), "Сервер не завершил перенос.")
            return rows

        def request_production_lock():
            reached_transfer_boundary.set()
            return lock_production_state()

        def request_snapshot():
            try:
                return self.read_signed_snapshot()
            finally:
                connection.close()

        with (
            patch.object(field_sync, "_live_state", side_effect=read_assignments),
            patch.object(field_sync, "lock_production_state", side_effect=request_production_lock),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            try:
                with transaction.atomic():
                    previous_version = lock_production_state().version
                    assignment.ended_at = timezone.now()
                    assignment.save(update_fields=["ended_at"])
                    HaulAssignment.objects.create(
                        truck=self.truck, excavator=destination, status=AssignmentStatus.ACCEPTED
                    )
                    new_version = bump_operational_state("Перенос тестового самосвала").version
                    reading = pool.submit(request_snapshot)
                    self.assertTrue(
                        reached_transfer_boundary.wait(10), "Планшет не начал чтение снимка."
                    )
            finally:
                transfer_committed.set()
            response = reading.result(timeout=10)

        self.assertEqual(response.status_code, 200, response.content[:200])
        snapshot = response.json()["snapshot"]
        version = snapshot["server_version"]
        self.assertIn(version, {previous_version, new_version})
        expected = destination if version == new_version else self.exc
        actual = snapshot["live_tokens"]["trucks"][str(self.truck.pk)]["target"]
        self.assertEqual(actual, expected.pk)
        for excavator in (self.exc, destination):
            card = snapshot["cards"][f"complex:{excavator.pk}"]["card"]
            trucks = card["shift_report"]["current_trucks"]
            self.assertEqual(self.truck.garage_number in trucks, excavator == expected)


    @skipUnlessDBFeature("has_select_for_update")
    def test_signed_read_uses_snapshot_without_taking_the_production_lock(self):
        from . import field_sync

        self.open()
        with patch.object(field_sync, "lock_production_state", side_effect=AssertionError):
            response = self.read_signed_snapshot()
        self.assertEqual(response.status_code, 200, response.content[:200])
        self.assertTrue(response.json()["snapshot"]["shift"]["is_open"])

    @skipUnlessDBFeature("has_select_for_update")
    def test_signed_read_rechecks_access_after_consuming_the_nonce(self):
        from . import field_sync

        self.open()
        consume = field_sync._consume_personal_read

        def revoke_after_proof(*args):
            result = consume(*args)
            transaction.on_commit(
                lambda: EmployeeAccess.objects.filter(pk=self.access.pk).update(is_active=False)
            )
            return result

        with patch.object(field_sync, "_consume_personal_read", side_effect=revoke_after_proof):
            response = self.read_signed_snapshot()
        self.assertEqual(response.json()["code"], "access_revoked")
        self.assertNotIn("snapshot", response.json())

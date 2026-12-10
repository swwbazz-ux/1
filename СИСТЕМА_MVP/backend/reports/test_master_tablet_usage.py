from datetime import datetime, timedelta
from unittest.mock import patch

from assignments.tablet_usage import TABLET_FOREGROUND, TABLET_INTERACTION, save_tablet_observation
from core.production_time import BUSINESS_TIME_ZONE
from django.test import TestCase
from django.urls import reverse
from shifts.models import EmployeeShift, ShiftType
from trips.models import DispatcherDutyWindow
from users.models import Employee, EmployeeAccess, Role

from reports.master_tablet_usage import master_tablet_usage_report


class MasterTabletUsageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.start = datetime(2026, 12, 10, 23, 59, tzinfo=BUSINESS_TIME_ZONE)
        cls.day = cls.start.date()
        cls.master = cls.create_access("mining_master", "Мастер на планшете")
        cls.other = cls.create_access("mining_master", "Мастер без сигналов")
        cls.manager = cls.create_access("manager", "Руководитель")
        cls.dispatcher = cls.create_access("dispatcher", "Диспетчер")
        cls.shift = cls.create_shift(cls.master, cls.start - timedelta(minutes=3))
        cls.create_shift(cls.other, cls.start - timedelta(minutes=5))

    @staticmethod
    def create_access(code, name):
        role, _ = Role.objects.get_or_create(code=code, defaults={"name": code})
        return EmployeeAccess.objects.create(
            employee=Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE),
            role=role,
            access_code="778899",
            status=EmployeeAccess.Status.ACTIVATED,
        )

    @staticmethod
    def create_shift(access, time):
        return EmployeeShift.objects.create(
            employee=access.employee,
            shift_type=ShiftType.NIGHT,
            workplace_code="mining_master",
            opened_at=time,
        )

    def sign_in(self, access, *, tablet=False, device="shared"):
        session = self.client.session
        session["employee_access_id"] = access.pk
        session["mining_master_tablet_device"] = tablet
        session["device_kind"] = device
        session.save()

    def heartbeat(self, time, *, interaction=False, path="/mining-master/tablet/"):
        with patch("assignments.tablet_usage.timezone.now", return_value=time):
            return self.client.post(
                reverse("application_session_heartbeat"),
                {
                    "path": path,
                    "tablet_usage": "1",
                    "tablet_interaction": "1" if interaction else "0",
                },
            )

    def test_records_only_authenticated_tablet_foreground_signals_in_own_shift(self):
        self.sign_in(self.master, tablet=True)
        for offset, interaction in [(0, True), (20, True), (60, True), (240, False)]:
            response = self.heartbeat(
                self.start + timedelta(seconds=offset), interaction=interaction
            )
            self.assertEqual(response.status_code, 204)

        periods = DispatcherDutyWindow.objects.filter(shift=self.shift, window_id=TABLET_FOREGROUND)
        self.assertEqual(periods.count(), 2)
        first = periods.order_by("started_at").first()
        self.assertEqual(first.last_seen_at, self.start + timedelta(minutes=1))
        self.assertEqual(
            DispatcherDutyWindow.objects.filter(window_id=TABLET_INTERACTION).count(), 2
        )

        results = master_tablet_usage_report(self.day, self.start + timedelta(minutes=5))
        night, _ = results["days"][0]["slots"]
        staff = {row["person"]: row for row in night["staff"]}
        self.assertIn("Экран подтверждён 1 мин", staff[self.master.employee.full_name]["summary"])
        self.assertIn("Минут с действиями 2", staff[self.master.employee.full_name]["summary"])
        self.assertEqual(staff[self.other.employee.full_name]["summary"], "Нет данных с планшета")
        self.assertEqual(night["count"], 2)
        self.assertIn("unknown", {part["overview_state"] for part in night["parts"]})
        self.assertEqual(sum(event["title"] == "Экран подтверждён" for event in night["events"]), 1)

    def test_ignores_regular_master_app_other_roles_and_closed_shifts(self):
        self.sign_in(self.master, tablet=False)
        self.assertEqual(self.heartbeat(self.start).status_code, 204)
        self.sign_in(self.master, tablet=True, device="personal")
        self.heartbeat(self.start)
        self.sign_in(self.master, tablet=True)
        self.heartbeat(self.start, path="/mining-master/")
        self.sign_in(self.dispatcher, tablet=True)
        self.heartbeat(self.start)
        self.sign_in(self.master, tablet=True)
        EmployeeShift.objects.filter(pk=self.shift.pk).update(closed_at=self.start)
        self.heartbeat(self.start + timedelta(seconds=10), interaction=True)
        self.assertFalse(DispatcherDutyWindow.objects.exists())

    def test_overlapping_tablet_sessions_count_time_and_minutes_once(self):
        for session in ("a", "b"):
            for seconds in (0, 30, 60):
                with patch(
                    "assignments.tablet_usage.timezone.now",
                    return_value=self.start + timedelta(seconds=seconds),
                ):
                    save_tablet_observation(self.master.employee_id, session * 64, interaction=True)
        save_at = self.start + timedelta(minutes=1)
        with patch("assignments.tablet_usage.timezone.now", return_value=save_at):
            save_tablet_observation(self.other.employee_id, "c" * 64, interaction=True)
        results = master_tablet_usage_report(self.day, self.start + timedelta(minutes=2))
        night, _ = results["days"][0]["slots"]
        screen = next(total for total in night["overview_totals"] if total["state"] == "on")
        self.assertEqual(screen["exact_duration"], "1 мин")
        self.assertEqual(night["count"], 2)
        last_action = [event for event in night["events"] if event["kind"] == "operation"][-1]
        self.assertIn(self.master.employee.full_name, last_action["person"])
        self.assertIn(self.other.employee.full_name, last_action["person"])

    def test_management_report_tab_and_access(self):
        url = reverse("management_master_tablet_usage")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.sign_in(self.master, tablet=True)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.sign_in(self.manager)
        with patch(
            "reports.master_tablet_usage.timezone.now",
            return_value=self.start + timedelta(minutes=10),
        ):
            response = self.client.get(url, {"date": self.day.isoformat()})
            partial = self.client.get(url, {"date": self.day.isoformat(), "partial": "1"})
        self.assertContains(response, 'data-management-tab="master_tablet_usage"')
        self.assertContains(response, "Смены горных мастеров")
        self.assertContains(response, "Журнал смены", count=3)
        self.assertContains(response, 'data-duty-lane="shift"')
        self.assertContains(response, 'data-duty-lane="window"')
        self.assertContains(partial, f'data-duty-day="{self.day.isoformat()}"')
        self.assertContains(partial, "Журнал смены", count=2)
        self.assertNotContains(partial, "Витрина руководства")
        self.assertContains(response, self.master.employee.full_name)
        self.assertContains(response, "Нет данных с планшета")

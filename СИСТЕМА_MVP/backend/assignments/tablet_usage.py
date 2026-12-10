"""История подтверждённых наблюдений с планшета горного мастера."""

import logging
from uuid import UUID

from django.db import DatabaseError
from django.utils import timezone
from django.utils.crypto import salted_hmac
from shifts.models import EmployeeShift
from trips.dispatcher_duty import WindowState, duty_write_transaction
from trips.models import DispatcherDutyWindow
from users.active_role import role_session_state
from users.live_monitor import ONLINE_WINDOW

logger = logging.getLogger(__name__)

TABLET_PREFIX = "/mining-master/tablet/"
TABLET_FOREGROUND = UUID(int=2)
TABLET_INTERACTION = UUID(int=3)


def record_tablet_usage(request):
    path = request.POST.get("path", "")
    if (
        request.POST.get("tablet_usage") != "1"
        or not request.session.get("mining_master_tablet_device")
        or request.session.get("device_kind") != "shared"
        or not (
            path == TABLET_PREFIX
            or path.startswith((TABLET_PREFIX + "dispatcher/", TABLET_PREFIX + "reports/"))
        )
        or getattr(request, "observer_mode", False)
    ):
        return

    auth = role_session_state(request)
    session_key = request.session.session_key
    if not session_key or not auth["authenticated"] or not auth["is_active"]:
        return
    access = auth["access"]
    if access.role.code != "mining_master":
        return

    digest = salted_hmac("master-tablet-usage-v1", session_key, algorithm="sha256").hexdigest()
    try:
        save_tablet_observation(
            access.employee_id, digest, interaction=request.POST.get("tablet_interaction") == "1"
        )
    except DatabaseError:
        # A failed observation must not interrupt the tablet or connection heartbeat.
        logger.exception("Could not save an observation from the mining master tablet")


@duty_write_transaction()
def save_tablet_observation(employee_id, digest, *, interaction):
    now = timezone.now()
    shift_id = (
        EmployeeShift.objects.select_for_update()
        .filter(
            employee_id=employee_id,
            workplace_code="mining_master",
            opened_at__lte=now,
            closed_at__isnull=True,
        )
        .order_by("-opened_at", "-pk")
        .values_list("pk", flat=True)
        .first()
    )
    if shift_id is None:
        return

    rows = DispatcherDutyWindow.objects.filter(
        shift_id=shift_id, session_digest=digest, state=WindowState.VISIBLE
    )

    def new_observation(window_id):
        rows.create(
            shift_id=shift_id,
            session_digest=digest,
            window_id=window_id,
            state=WindowState.VISIBLE,
            started_at=now,
            last_seen_at=now,
            last_sequence=1,
        )

    visible = rows.filter(window_id=TABLET_FOREGROUND).order_by("-pk").first()
    if visible and now <= visible.last_seen_at + ONLINE_WINDOW:
        if now > visible.last_seen_at:
            visible.last_seen_at = now
            visible.save(update_fields=["last_seen_at"])
    else:
        new_observation(TABLET_FOREGROUND)

    if interaction:
        minute = now.replace(second=0, microsecond=0)
        sample = (
            rows.filter(window_id=TABLET_INTERACTION, started_at__gte=minute, started_at__lte=now)
            .order_by("-pk")
            .first()
        )
        if sample:
            sample.last_seen_at = now
            sample.save(update_fields=["last_seen_at"])
        else:
            new_observation(TABLET_INTERACTION)

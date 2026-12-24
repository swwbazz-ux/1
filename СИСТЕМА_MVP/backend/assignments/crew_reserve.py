"""Published reserve for the read-only crew sheet and its production-day timeline."""
from collections import defaultdict
from datetime import datetime, timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils.timezone import is_aware

from core.production_time import production_day_bounds
from users.excavator_machine_access import personnel_only
from users.models import AdminActionLog, Employee

from .crew_activity import _event
from .crew_watch_swap import SWAP_ACTION
from .deputy_views import _employee_short_name
from .models import CrewOffEquipment, CrewPlanSlot, OffEquipmentStatus
from .reserve import _profession, reserve_export_rows
from .reserve_exports import reserve_groups
from .reserve_period import current_watch


def _carried(day, entries, receipts, start):
    """Only a stamped reserve can cross 07:00. Never consult today's watch for an old date."""
    previous_swap = AdminActionLog.objects.filter(
        action_code=SWAP_ACTION, object_type='HousingPreparation', created_at__lt=start,
    ).order_by('-created_at', '-pk').values_list('pk', flat=True).first() or 0
    result = {}
    for row in entries:
        logs = receipts[str(row.pk)]
        if not logs:
            continue
        stamp = logs[-1].undo_payload.get('reserve') or {}
        if (stamp.get('employee') != row.employee_id or stamp.get('version') != row.updated_at.isoformat()
                or stamp.get('watch', '').rpartition(':')[2] != str(previous_swap)
                or (stamp.get('until') and stamp['until'] < day.isoformat())):
            continue
        result[row.employee_id] = stamp.get('profession', '')
    return result


def _changes(row, logs):
    """Manual edits reuse one row. Before automatic releases were logged, its last change is also evidence."""
    for log in logs:
        payload = log.undo_payload
        if log.new_value == OffEquipmentStatus.RESERVE.label:
            stamp = payload.get('reserve') or {}
            if stamp.get('employee', row.employee_id) == row.employee_id:
                yield log.created_at, row.employee_id, stamp.get('profession', '')
        else:
            at = log.created_at
            if payload.get('reserve_ended_at'):
                effective = datetime.fromisoformat(payload['reserve_ended_at'])
                if is_aware(effective):
                    at = effective
            yield at, row.employee_id, None
    reserved = row.status == OffEquipmentStatus.RESERVE
    if not logs or (logs[-1].new_value == OffEquipmentStatus.RESERVE.label) != reserved:
        yield row.updated_at, row.employee_id, '' if reserved else None


class ReserveHistory:
    """Replay only the selected day, seeded with each person's last valid mark before it."""

    def __init__(self, day, now, editions):
        start, end = production_day_bounds(day)
        stop = min(end, now + timedelta(microseconds=1))
        newer = CrewOffEquipment.objects.filter(
            employee_id=OuterRef('employee_id'), work_date__gt=OuterRef('work_date'), work_date__lt=day,
        )
        earlier = list(CrewOffEquipment.objects.filter(
            ~Exists(newer), work_date__lt=day, status=OffEquipmentStatus.RESERVE,
        ).only('employee_id', 'updated_at'))
        daily = list(CrewOffEquipment.objects.filter(work_date=day).only('employee_id', 'updated_at', 'status'))
        receipts = defaultdict(list)
        logs = AdminActionLog.objects.filter(
            Q(old_value=OffEquipmentStatus.RESERVE.label) | Q(new_value=OffEquipmentStatus.RESERVE.label),
            action_code='crew_off_equipment_published', object_type='CrewOffEquipment',
            object_id__in=[str(row.pk) for row in earlier + daily],
        ).only('object_id', 'new_value', 'created_at', 'undo_payload').order_by('created_at', 'pk')
        for log in logs:
            receipts[log.object_id].append(log)
        self.initial = _carried(day, earlier, receipts, start) if earlier else {}
        # A handover ends the outgoing reserve even before the next plan is published.
        self.steps = [(e.effective_at, None, None) for e in editions if e.handover]
        daily_only = {}
        for row in daily:
            logs = receipts[str(row.pk)]
            if not logs and not start <= row.updated_at < end and end <= now:
                # Imported daily marks have a date but no reliable time. Do not
                # turn the import timestamp into a historical event.
                daily_only[row.employee_id] = row.status
                continue
            for change in _changes(row, logs):
                if start <= change[0] < stop:
                    self.steps.append(change)
        self.steps.sort(key=lambda item: item[0])
        ids = set(self.initial) | {pk for _, pk, job in self.steps if job is not None}
        ids.update(pk for pk, status in daily_only.items() if status == OffEquipmentStatus.RESERVE)
        self.people = personnel_only(Employee.objects.filter(pk__in=ids, is_protected=False)).select_related(
            'personnel_position',
        ).only('full_name', 'position', 'personnel_position__name').in_bulk()
        self.events = []
        self.final = self._replay(day=day)
        for pk, status in daily_only.items():
            if status == OffEquipmentStatus.RESERVE and not any(e.handover for e in editions):
                self.final[pk] = ''
            else:
                self.final.pop(pk, None)

    def _replay(self, *, day=None, cutoff=None):
        active = self.initial.copy()
        for at, pk, job in self.steps:
            if cutoff is not None and at >= cutoff:
                break
            if pk is None:
                active.clear()
                continue
            was_reserved = pk in active
            if job is None:
                active.pop(pk, None)
            else:
                active[pk] = job
            if day and was_reserved != (pk in active) and pk in self.people:
                kind, title = ('reserve', 'В резерве') if pk in active else ('reserve_end', 'Выход из резерва')
                self.events.append(dict(_event(day, at, kind, title), category='reserve',
                                        name=_employee_short_name(self.people[pk].full_name)))
        return active

    def rows(self, cutoff=None):
        active = self._replay(cutoff=cutoff) if cutoff is not None else self.final
        return [
            {'employee_id': pk, 'full_name': self.people[pk].full_name, 'profession': job or _profession(self.people[pk])}
            for pk, job in active.items() if pk in self.people
        ]


def sheet_reserve(day, edition, activity, *, history=None, cutoff=None):
    if history is None:
        rows = reserve_export_rows(work_date=day, watch=current_watch())
    else:
        rows = history.rows(cutoff)
    if not rows:
        return [], set()
    # Include the original operator, the reported replacement and the second seat,
    # even if a machine is outside the visible subset of the report.
    seats = CrewPlanSlot.objects.filter(plan_id__in=edition.plans.values()).order_by().values_list(
        'employee_id', 'reported_employee_id', 'secondary_employee_id',
    )
    occupied = {pk for seat in seats for pk in seat if pk}
    if activity:
        # A completed stint remains in the daily journal. It does not occupy
        # a seat when the worker is explicitly put back in reserve afterwards.
        moment = activity.selected['moment'] if activity.selected else min(activity.now, activity.end)
        occupied.update(p.person_id for p in activity.periods
                        if p.start <= moment and (not p.end or p.end > moment))
    available = [row for row in rows if row['employee_id'] not in occupied]
    return reserve_groups(available), {row['employee_id'] for row in available}

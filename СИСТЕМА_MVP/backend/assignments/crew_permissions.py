"""Права на рабочую расстановку. Состав бригады не определяет владельца черновика."""
from dataclasses import dataclass
from functools import cached_property

from django.core.exceptions import ValidationError

from core.production_time import production_work_date
from settlement.models import HousingPreparation
from settlement.watch_arrival_scope import deputy_can_access_draft
from users.deputy_seats import employee_seat
from users.models import AdminActionLog, DeputySeat

from .crew_watch_swap import pending_handover, saved_handover
from .deputy_scope import _deputy_brigades
from .housing_crew import housing_workspaces, unseated_placement_admin


READ_ONLY_MESSAGE = 'Эту вахту можно только просматривать. Откройте свою вахту для изменений.'


@dataclass(frozen=True)
class PlacementWatches:
    active: HousingPreparation | None
    upcoming: HousingPreparation | None
    receipt: AdminActionLog | None
    awaiting_swap: bool

    @classmethod
    def load(cls, *, lock=False):
        active, upcoming = housing_workspaces(lock=lock)
        receipt = saved_handover(active)
        # Расселение может уже смениться, а рабочие экипажи ещё не переданы.
        waiting = bool(active and not receipt and (
            pending_handover(active) or (
                (active.activated_at or not upcoming)
                and not active.crew_plans.filter(preparation_transferred_at__isnull=False).exists()
            )
        ))
        return cls(active, upcoming, receipt, waiting)

    @cached_property
    def current_seat(self):
        if self.active:
            return self.active.outgoing_watch_seat if self.awaiting_swap else self.active.incoming_watch_seat
        if self.upcoming:
            return self.upcoming.outgoing_watch_seat
        # До первой карты поддерживаем площадку с единственным назначенным заместителем.
        # При двух руководителях угадывать владельца по дате или автору черновика нельзя.
        seats = list(DeputySeat.objects.filter(employee__isnull=False).values_list('code', flat=True))
        return seats[0] if len(seats) == 1 and not HousingPreparation.objects.exists() else ''

    @property
    def current_name(self):
        if self.active:
            return self.active.watch_leader_name(incoming=not self.awaiting_swap, short=True)
        return self.upcoming.watch_leader_name(incoming=False, short=True) if self.upcoming else ''

    def can_edit_current(self, employee):
        seat = employee_seat(employee)
        return seat == self.current_seat if seat else unseated_placement_admin(employee)

    def can_edit_draft(self, employee, *, project=None, work_date=None):
        if project:
            # A dated brigade project can be prepared before its deputy takes over.
            if not deputy_can_access_draft(project, _deputy_brigades(employee)):
                return False
            if work_date and work_date > production_work_date():
                return True
        return self.can_edit_current(employee)


def require_current_crew(employee, *, project=None, work_date=None):
    """Call inside the same transaction as the write, before opening or locking drafts."""
    if not PlacementWatches.load(lock=True).can_edit_draft(employee, project=project, work_date=work_date):
        raise ValidationError(READ_ONLY_MESSAGE, code='watch_read_only')

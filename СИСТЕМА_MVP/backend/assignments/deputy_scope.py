from dataclasses import dataclass
from datetime import date

from django.core.exceptions import ValidationError

from core.production_time import production_work_date
from rotations.employee_watch_profile_changes import watch_profiles_on_date
from rotations.services import approved_watch_extensions_on
from settlement.preparation_extensions import preparation_extension_review, preparation_extension_storage
from users.deputy_seats import employee_seat, seat_scope
from users.schedule_watches import belongs_to_deputy_watch

from .housing_crew import housing_workspaces, unseated_placement_admin


ALL_BRIGADES = ('1', '2', '3', '4')


def _deputy_brigades(deputy):
    seat = employee_seat(deputy)
    if not seat and unseated_placement_admin(deputy):
        return ALL_BRIGADES
    return seat_scope(seat)


@dataclass(frozen=True)
class _ClerkExtension:
    extension_end: date


def _clerk_extensions(board, work_date, employee_ids):
    """Only the receiving watch's reviewed list grants temporary placement access."""
    if board.state == board.State.ARCHIVED:
        return {}
    try:
        draft = preparation_extension_storage(board).load()
        if not draft:
            return {}
    except OSError:
        return {}
    # The arrivals file only warns against assigning a second bed. It is not
    # required to confirm an extension and cannot override a clerk's decision.
    review = preparation_extension_review(board, draft, arrivals=None)
    # A preparation keeps its original arrival date even after check-in begins.
    day = max(work_date, production_work_date())
    return {
        row['person']['id']: _ClerkExtension(row['ends_on'])
        for row in review['rows']
        if row['status'] in ('ready', 'placed') and row['listed']
        and (employee_ids is None or row['person']['id'] in employee_ids)
        and (row['starts_on'] or board.arrival_from) <= day <= row['ends_on']
    }


def _deputy_extensions(deputy, work_date, *, employee_ids=None, housing=None, include_clerk=False):
    """Keep clerk decisions local to manual placement, outside official routing and bulk import."""
    seat = employee_seat(deputy)
    if not seat and not unseated_placement_admin(deputy):
        return {}

    profile = watch_profiles_on_date(work_date, [deputy.pk]).get(deputy.pk)
    composition = profile and profile.watch_composition_id
    if employee_ids is not None:
        employee_ids = set(employee_ids)
        if not employee_ids:
            return {}
    extensions = {}
    if composition:
        extensions = approved_watch_extensions_on(
            work_date, employee_ids=employee_ids, watch_composition_id=composition,
        )
        if not include_clerk and housing is None:
            return extensions

    # A future map must never add people to today's live assignment board.
    board = housing if housing is not None else housing_workspaces()[0]
    if not board or not seat or board.incoming_watch_seat != seat or work_date < board.arrival_from:
        return extensions
    # Older deputy cards can lack a composition. The linked active housing
    # roster can still confirm who actually stayed with this deputy.
    if not composition and board.state == board.State.ACTIVE:
        members = {place['employee'] for place in board.beds.values() if place.get('employee')}
        if employee_ids is not None:
            members.intersection_update(employee_ids)
        extensions = approved_watch_extensions_on(work_date, employee_ids=members)
    if include_clerk or housing is not None:
        for pk, extension in _clerk_extensions(board, work_date, employee_ids).items():
            extensions.setdefault(pk, extension)
    return extensions


def _in_deputy_roster(employee, brigades, extensions, profiles):
    if brigades == ALL_BRIGADES or employee.pk in extensions:
        return True
    return belongs_to_deputy_watch(profiles.get(employee.pk), brigades)


def validate_current_roster(deputy, candidate, work_date):
    scope = _deputy_brigades(deputy)
    if scope == ALL_BRIGADES:
        return
    profiles = watch_profiles_on_date(work_date, [candidate.pk])
    if _in_deputy_roster(candidate, scope, (), profiles):
        return
    extensions = _deputy_extensions(deputy, work_date, employee_ids=[candidate.pk], include_clerk=True)
    if not _in_deputy_roster(candidate, scope, extensions, profiles):
        raise ValidationError('У сотрудника другой бригады нет согласованного продления на эту дату.')

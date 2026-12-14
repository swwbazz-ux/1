from rotations.employee_watch_profile_changes import watch_profiles_on_date
from rotations.services import approved_watch_extensions_on
from users.deputy_seats import employee_seat, seat_scope
from users.schedule_watches import belongs_to_deputy_watch

from .housing_crew import housing_workspaces, unseated_placement_admin


ALL_BRIGADES = ('1', '2', '3', '4')


def _deputy_brigades(deputy):
    seat = employee_seat(deputy)
    if not seat and unseated_placement_admin(deputy):
        return ALL_BRIGADES
    return seat_scope(seat)


def _deputy_extensions(deputy, work_date, *, employee_ids=None):
    if not _deputy_brigades(deputy):
        return {}

    profile = watch_profiles_on_date(work_date, [deputy.pk]).get(deputy.pk)
    if profile and profile.watch_composition_id:
        return approved_watch_extensions_on(
            work_date, employee_ids=employee_ids, watch_composition_id=profile.watch_composition_id,
        )

    # Older deputy cards can lack a composition. The linked active housing
    # roster can still confirm who actually stayed with this deputy.
    active, _ = housing_workspaces()
    if (not active or work_date < active.arrival_from or not active.incoming_watch_seat
            or active.incoming_watch_seat != employee_seat(deputy)):
        return {}
    members = {seat['employee'] for seat in active.beds.values() if seat.get('employee')}
    if employee_ids is not None:
        members.intersection_update(employee_ids)
    return approved_watch_extensions_on(work_date, employee_ids=members)


def _in_deputy_roster(employee, brigades, extensions, profiles):
    if brigades == ALL_BRIGADES or employee.pk in extensions:
        return True
    return belongs_to_deputy_watch(profiles.get(employee.pk), brigades)

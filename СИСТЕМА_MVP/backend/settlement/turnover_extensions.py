"""Identify extensions at the watch boundary, including historical handovers."""
from datetime import timedelta

from django.db import DEFAULT_DB_ALIAS

from rotations.models import WatchExtensionCase
from users.models import Employee

from .models import HousingPreparation


def protected_employee_ids(employee_ids, change_date, *, using='default') -> set[int]:
    """Never infer a departure while an extension is active or awaiting a decision.

    The date is local to the camp. An extension can start on the first day
    *after* the outgoing watch ends, with no night away from the camp.
    This check does not depend on the stay still being open or on today's date.
    """
    # The import parser calls settlement.services, which also handles handovers.
    from .current_housing_import import _name_key
    from .preparation_extensions import preparation_extension_review, preparation_extension_storage

    candidates = {pk for pk in employee_ids if pk is not None}
    if not candidates:
        return set()
    next_day = change_date + timedelta(days=1)
    decisions = WatchExtensionCase.DecisionStatus
    protected = set(WatchExtensionCase.objects.using(using).filter(
        response__employee_id__in=candidates,
        decision_status__in=(decisions.APPROVED, decisions.PENDING),
        extension_start__lte=next_day, extension_end__gte=change_date,
    ).order_by().values_list('response__employee_id', flat=True))
    if protected == candidates:
        return protected

    # The roster belongs to the incoming board, even once archived. Do not
    # carry an undated extension from an earlier rotation into this one.
    boards = HousingPreparation.objects.using(using).filter(
        arrival_from__lte=change_date, arrival_until__gte=change_date - timedelta(days=1),
    ).only('arrival_from', 'arrival_until', 'arrival_decisions', 'beds')
    unmatched_numbers, unmatched_names = set(), set()
    for board in boards:
        try:
            draft = preparation_extension_storage(board).load()
            if draft is None:
                continue
            # The roster reviewer resolves identities against the default
            # HR directory. Never match a non-default database against it.
            if using != DEFAULT_DB_ALIAS:
                return candidates
            review = preparation_extension_review(board, draft, None)
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            # An unreadable roster is not evidence that everybody is leaving.
            return candidates
        for row in review['rows']:
            if row['status'] in ('removed', 'ignored', 'off_watch', 'declined'):
                continue
            if row['starts_on'] and row['starts_on'] > next_day:
                continue
            if row['ends_on'] and row['ends_on'] < change_date:
                continue
            employee = row['person']['id'] if row['person'] else row.get('linked_employee')
            if employee in candidates:
                protected.add(employee)
            elif not employee:
                # Ambiguous imports cannot establish a specific person's
                # extension, but they must block automatic release for a match.
                if row['number']:
                    unmatched_numbers.add(row['number'].strip())
                if row['name']:
                    unmatched_names.add(_name_key(row['name']))
    if unmatched_numbers or unmatched_names:
        people = Employee.objects.using(using).filter(pk__in=candidates - protected)
        for pk, number, name in people.values_list('pk', 'personnel_number', 'full_name'):
            if (number and number.strip() in unmatched_numbers) or _name_key(name) in unmatched_names:
                protected.add(pk)
    return protected

"""Apply the deputy's watch to a draft or to the calendar saved with an archive."""

from django.db.models import Q

from shifts.models import WatchPeriodBrigadePhaseVersion
from users.models import WorkSchedule
from users.schedule_watches import SCHEDULE_DESIGNATIONS, deputy_brigade_numbers, schedule_code_for_document

from .models import WatchArrivalDraft


def deputy_watch_records(queryset, scope, *, archived=False):
    numbers = tuple(int(value) for value in scope)
    if set(numbers) == {1, 2, 3, 4}:
        return queryset
    schedule_field = 'snapshot__schedule' if archived else 'work_schedule_id'
    number_field = 'snapshot__brigade__in' if archived else 'brigade_number__in'

    def matches_numbers(code):
        scoped = [int(n) for n in deputy_brigade_numbers(scope, code)]
        return Q(**{number_field: scoped})

    allowed = Q(**{number_field: numbers})
    schedules = WorkSchedule.objects.filter(code__in=SCHEDULE_DESIGNATIONS).values_list('pk', 'code')
    for schedule_id, code in schedules:
        schedule_match = Q(**{schedule_field: schedule_id})

        matched = matches_numbers(code)
        if code in ('schedule_11', 'schedule_12'):
            # A confirmed /1 document may have been stored under the plain ID.
            versions = WatchPeriodBrigadePhaseVersion.objects.filter(
                work_schedule_id=schedule_id, confirmed_at__isnull=False,
            )
            if not archived:
                versions = versions.filter(status=WatchPeriodBrigadePhaseVersion.Status.CONFIRMED)
            key = 'pk' if archived else 'watch_period_id'
            legacy_ids = [
                record_id for record_id, label in versions.values_list(key, 'source_snapshot__schedule__designation')
                if schedule_code_for_document(code, label) == f'{code}_1_2026'
            ]
            if legacy_ids:
                lookup = 'snapshot__phase_version__in' if archived else 'target_id__in'
                legacy = Q(**{lookup: legacy_ids})
                matched = (~legacy & matched) | (legacy & matches_numbers(f'{code}_1_2026'))
        allowed = (~schedule_match & allowed) | (schedule_match & matched)
    return queryset.filter(allowed)


def deputy_can_access_draft(draft, scope):
    return deputy_watch_records(WatchArrivalDraft.objects.filter(pk=draft.pk), scope).exists()

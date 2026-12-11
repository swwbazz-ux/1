"""Read access to brigade archives and future arrival projects for a permanent deputy seat."""

from datetime import date

from django.db.models import OuterRef, Subquery

from shifts.models import WatchPeriodBrigadePhaseVersion
from users.deputy_seats import seat_scope
from users.schedule_watches import schedule_code_for_document
from users.watch_rules import watch_rules_for_dates, watch_seat_for

from .models import WatchArrivalDraft


def archive_start_date(raw):
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def _archive_profiles(queryset):
    rows = list(queryset.order_by().values_list(
        'pk', 'watch_period_id', 'snapshot__phase_version', 'snapshot__schedule', 'snapshot__brigade', 'snapshot__starts',
        'snapshot__watch_seat',
    ))
    versions = {
        pk: (period, schedule, schedule_code_for_document(code, label))
        for pk, period, schedule, code, label in WatchPeriodBrigadePhaseVersion.objects.filter(
            pk__in={r[2] for r in rows if type(r[2]) is int}, confirmed_at__isnull=False,
        ).values_list('pk', 'watch_period_id', 'work_schedule_id', 'work_schedule__code', 'source_snapshot__schedule__designation')
    }
    for pk, period, version_id, schedule, brigade, starts, saved_seat in rows:
        if type(version_id) is not int or type(schedule) is not int or type(brigade) is not int:
            continue
        signed = versions.get(version_id)
        day = archive_start_date(starts)
        if day and signed and (period, schedule) == signed[:2] and signed[2]:
            yield pk, day, signed[2], brigade, saved_seat


def _draft_profiles(queryset):
    signed = WatchPeriodBrigadePhaseVersion.objects.filter(
        watch_period_id=OuterRef('target_id'), work_schedule_id=OuterRef('work_schedule_id'),
        status=WatchPeriodBrigadePhaseVersion.Status.CONFIRMED, confirmed_at__isnull=False,
    )
    rows = queryset.order_by().annotate(
        designation=Subquery(signed.values('source_snapshot__schedule__designation')[:1]),
    ).values_list('pk', 'target__starts_on', 'work_schedule__code', 'brigade_number', 'designation')
    for pk, day, code, brigade, label in rows:
        yield pk, day, schedule_code_for_document(code, label) if label is not None else code, brigade, None


def deputy_watch_records(queryset, scope, *, archived=False):
    """Use the archive's original calendar or the draft's target date, batching version reads."""
    if set(scope) == {'1', '2', '3', '4'}:
        return queryset
    seat = next((key for key in ('a', 'b') if tuple(scope) == seat_scope(key)), '')
    if not seat:
        return queryset.none()
    rows = list(_archive_profiles(queryset) if archived else _draft_profiles(queryset))
    rules = watch_rules_for_dates({day for _, day, _, _, saved in rows if saved is None})
    visible = [pk for pk, day, code, brigade, saved in rows
               if (watch_seat_for(rules[day], code, brigade) if saved is None else saved) == seat]
    return queryset.filter(pk__in=visible)


def deputy_can_access_draft(draft, scope):
    return deputy_watch_records(WatchArrivalDraft.objects.filter(pk=draft.pk), scope).exists()

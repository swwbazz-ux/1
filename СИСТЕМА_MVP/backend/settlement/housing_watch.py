from collections import Counter, defaultdict
from datetime import date, timedelta
from urllib.parse import urlencode

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from assignments.deputy_views import ALL_BRIGADES, DEPUTY_ROLE_CODE, _deputy_brigades
from core.production_time import business_localtime, production_day_bounds, production_work_date
from rotations.employee_watch_profile_changes import watch_profiles_on_date
from rotations.models import ArrivalRosterRoutingRow, ArrivalRosterVersion
from shifts.models import WatchPeriod, WatchPeriodBrigadePhaseVersion
from users.models import Employee, EmployeeAccess
from users.schedule_watches import WATCH_BY_BRIGADE, deputy_brigade_numbers, schedule_code_for_document

from .bed_availability import planned_blocked_bed_ids
from .cohorts import eligible_official_assignments, official_assignment_matches_period
from .control import lock_settlement_write_lease
from .current_housing_import import _name_key
from .intervals import intervals_overlap, occupancy_overlaps_period
from .models import EmployeeBedOccupancy, PhysicalBed, SettlementWatchTemplate, WatchHousingPlan
from .personnel_categories import employee_settlement_category
from .services import effective_occupancy_at_q
from .watch_arrival import SHIFT_LABEL, confirmed_roster

CHECKIN_PREFIX = 'housing:'
CHECKIN_SALT = 'settlement.active_housing_plan'
EXCEL_TEMPLATES = Q(snapshot__source_kind='next_excel')


def _plans():
    return WatchHousingPlan.objects.select_related('watch__watch_composition', 'previous_watch', 'template')


def watch_slots(moment):
    day = production_work_date(moment)
    periods = WatchPeriod.objects.filter(is_active=True, watch_composition__isnull=False)
    active_plan = _plans().filter(activated_at__isnull=False, watch__in=periods).order_by('-watch__starts_on').first()
    if active_plan:
        current = active_plan.watch
    else:
        # A prepared next arrival stays in its slot when its calendar date starts.
        due = _plans().filter(
            activated_at__isnull=True, previous_watch__in=periods,
            watch__in=periods.filter(starts_on__lte=day, ends_on__gte=day),
        ).order_by('watch__starts_on').first()
        current = due.previous_watch if due else periods.filter(
            starts_on__lte=day, ends_on__gte=day,
        ).order_by('-starts_on', 'pk').first()
    future = periods.filter(ends_on__gte=day)
    if current:
        future = future.filter(starts_on__gt=current.starts_on)
    else:
        future = future.filter(starts_on__gte=day)
    options = list(future.order_by('starts_on', 'pk')[:2])
    ambiguous = len(options) == 2 and options[0].starts_on == options[1].starts_on
    upcoming = options[0] if options and not ambiguous else None
    next_plan = _plans().filter(watch=upcoming, activated_at__isnull=True).first() if upcoming else None
    return current, upcoming, active_plan, next_plan, ambiguous


def watch_title(period, *, batch=None):
    if period is None:
        return ''
    deputies = list(Employee.objects.filter(
        is_active=True, status=Employee.Status.ACTIVE,
        accesses__role__code=DEPUTY_ROLE_CODE,
        accesses__status=EmployeeAccess.Status.ACTIVATED, accesses__is_active=True,
    ).distinct())
    if not period.watch_composition_id:
        return period.name
    deputy_profiles = watch_profiles_on_date(period.starts_on, [person.pk for person in deputies])
    explicit = [person for person in deputies if (profile := deputy_profiles.get(person.pk))
                and profile.watch_composition_id == period.watch_composition_id]
    if len(explicit) == 1:
        return f'Вахта · {explicit[0].full_name.split()[0]}'
    if batch is None:
        try:
            batch = confirmed_roster(period)
        except ValidationError:
            return period.name
    employee_ids = set(batch.rows.filter(employee__isnull=False).values_list('employee_id', flat=True))
    crew = watch_profiles_on_date(period.starts_on, employee_ids)
    if crew.keys() != employee_ids:
        return period.name
    calendars = {
        schedule_id: schedule_code_for_document(code, label)
        for schedule_id, code, label in period.brigade_phase_versions.filter(
            status=WatchPeriodBrigadePhaseVersion.Status.CONFIRMED, confirmed_at__isnull=False,
        ).values_list('work_schedule_id', 'work_schedule__code', 'source_snapshot__schedule__designation')
    }
    profiles = {
        (calendars.get(profile.work_schedule_id, profile.schedule_code), profile.brigade_number)
        for profile in crew.values()
        if profile.watch_composition_id == period.watch_composition_id
    }
    if any(number not in WATCH_BY_BRIGADE.get(code, {}) for code, number in profiles):
        return period.name
    scoped = [
        person for person in deputies
        if (scope := _deputy_brigades(person)) != ALL_BRIGADES and profiles
        and all(str(number) in deputy_brigade_numbers(scope, code) for code, number in profiles)
    ]
    return f'Вахта · {scoped[0].full_name.split()[0]}' if len(scoped) == 1 else period.name


def roster_members(batch):
    return list(batch.rows.filter(
        route_state__in=(ArrivalRosterRoutingRow.RouteState.TO_CLERK, ArrivalRosterRoutingRow.RouteState.TO_DEPUTY),
        employee__is_active=True, employee__status=Employee.Status.ACTIVE,
        participation_snapshot__participation_status__in=('arriving', 'additional'),
    ).select_related('employee__personnel_position').order_by('employee__full_name', 'pk'))


def bed_options(*, include_unavailable=False):
    beds = PhysicalBed.objects.filter(room__dormitory__number__in=('5', '6'), room__dormitory__kind='own')
    if not include_unavailable:
        beds = beds.filter(room__dormitory__is_active=True, room__transfer_status='transferred')
    return list(beds.select_related('room__dormitory').order_by(
        'room__dormitory__number', 'room__floor', 'room__number', 'block', 'position',
    ))


def bed_label(bed):
    return f'{bed.room.number}{bed.get_block_display()}{bed.position}'


def bed_address(bed):
    return f'КИС-{bed.room.dormitory.number} · {bed.room.floor} этаж · {bed_label(bed)}'


def excel_suggestions(template, members, beds):
    """An Excel number can identify a worker. A name match needs operator review."""
    numbers, names = defaultdict(list), defaultdict(list)
    member_counts = Counter(row.employee_id for row in members)
    for member in members:
        employee = member.employee
        if member_counts[employee.pk] == 1:
            if employee.personnel_number:
                numbers[employee.personnel_number].append(employee)
            names[_name_key(employee.full_name)].append(employee)
    proposals = defaultdict(list)
    unresolved = []
    bed_codes = {bed.stable_id for bed in beds}
    for entry in template.snapshot['entries']:
        number = entry.get('workbook_personnel_number')
        name = _name_key(entry['name'])
        matches = numbers[number] if number else names[name]
        if len(matches) != 1 or entry['bed_id'] not in bed_codes:
            unresolved.append(entry)
            continue
        employee = matches[0]
        if not number and entry.get('employee_id') != employee.pk:
            unresolved.append(entry)
            continue
        proposals[str(employee.pk)].append((entry, bool(number and name == _name_key(employee.full_name))))
    counts = Counter(entry['bed_id'] for matched in proposals.values() for entry, _ in matched)
    suggestions = {}
    for key, matched in proposals.items():
        if len(matched) != 1 or counts[matched[0][0]['bed_id']] != 1:
            unresolved.extend(entry for entry, _ in matched)
        else:
            suggestions[key] = matched[0]
    return suggestions, unresolved


def refreshed_beds(plan, batch, template):
    members = roster_members(batch)
    suggestions, _ = excel_suggestions(template, members, bed_options())
    previous = plan.beds if plan else {}
    used = {bed for bed in previous.values() if bed}
    result = {}
    counts = Counter(row.employee_id for row in members)
    for member in members:
        key = str(member.employee_id)
        if counts[member.employee_id] != 1:
            continue
        if key in previous:
            result[key] = previous[key]
        elif key in suggestions:
            entry, verified = suggestions[key]
            if verified and entry['bed_id'] not in used:
                result[key] = entry['bed_id']
                used.add(entry['bed_id'])
    return result


def stay_dates(member, period):
    try:
        arrival = date.fromisoformat(member.dates_snapshot.get('arrival_on') or '')
        departure = date.fromisoformat(member.dates_snapshot.get('departure_on') or '')
    except ValueError:
        return None, None
    if not period.starts_on - timedelta(days=1) <= arrival < departure <= period.ends_on:
        return None, None
    return arrival, departure


def _unique_assignments(members, period):
    by_employee = defaultdict(list)
    for assignment in eligible_official_assignments(
        employee_ids=[row.employee_id for row in members], period=period,
    ).select_related('equipment', 'source_crew_plan_slot__plan'):
        by_employee[assignment.employee_id].append(assignment)
    return {
        key: values[0] for key, values in by_employee.items()
        if len(values) == 1 and official_assignment_matches_period(values[0], period)
    }


def plan_rows(plan, batch, moment):
    members = roster_members(batch)
    member_counts = Counter(row.employee_id for row in members)
    beds = bed_options()
    by_code = {bed.stable_id: bed for bed in beds}
    proposals, unmatched = excel_suggestions(plan.template, members, beds)
    reserved = planned_blocked_bed_ids(moment=moment)
    assignments = _unique_assignments(members, plan.watch)
    occupancies = list(EmployeeBedOccupancy.objects.filter(
        Q(physical_bed__room_id__in={bed.room_id for bed in beds})
        | Q(resident__employee_id__in=member_counts),
        replaced_by_application__isnull=True, replaced_by_occupancy__isnull=True,
        starts_at__lt=production_day_bounds(plan.watch.ends_on)[1],
    ).filter(
        Q(ends_at__isnull=True) | Q(ends_at__gt=moment),
        Q(terminated_at__isnull=True) | Q(terminated_at__gt=moment),
    ).select_related('resident', 'physical_bed'))
    by_room = defaultdict(list)
    by_employee = defaultdict(list)
    for stay in occupancies:
        by_room[stay.physical_bed.room_id].append(stay)
        by_employee[stay.resident.employee_id].append(stay)

    rows = []
    today = business_localtime(moment).date()
    for member in members:
        employee = member.employee
        key = str(employee.pk)
        bed = by_code.get(plan.beds.get(key))
        arrival, departure = stay_dates(member, plan.watch)
        official = assignments.get(employee.pk)
        start = (moment if arrival <= today else production_day_bounds(arrival)[0]) if arrival else None
        end = production_day_bounds(departure)[0] if departure else None
        overlaps = [
            stay for stay in by_room[bed.room_id]
            if start and end > start and occupancy_overlaps_period(occupancy=stay, starts_at=start, ends_at=end)
        ] if bed else []
        housed = bool(bed and any(
            stay.physical_bed_id == bed.pk and stay.resident_id == member.resident_id and stay.starts_at <= moment
            for stay in overlaps
        ))
        issues = []
        if member_counts[employee.pk] != 1:
            issues.append('В утверждённом списке повторяется сотрудник.')
        if not arrival or end <= start or (
            arrival < plan.watch.starts_on and (not official or official.shift_type != 'night')
        ):
            issues.append('Сверьте даты заезда и выезда в списке табельщика.')
        if not bed:
            issues.append('Выберите койку.')
        elif not housed and bed.pk in reserved:
            issues.append('Койка в резерве или подготовлена для другого приезда.')
        if not housed and any(stay.physical_bed_id == bed.pk for stay in overlaps):
            issues.append('Койка занята в эти даты. Дождитесь выезда или выберите другое место.')
        if not housed and start and end > start and any(
            occupancy_overlaps_period(occupancy=stay, starts_at=start, ends_at=end)
            for stay in by_employee[employee.pk]
        ):
            issues.append('У сотрудника уже есть действующее проживание на эти даты.')
        candidate = proposals.get(key)
        rows.append({
            'employee': employee, 'key': key, 'bed': bed, 'address': bed_address(bed) if bed else '',
            'arrival': arrival, 'departure': departure, 'start': start, 'end': end, 'housed': housed,
            'shift': official.shift_type if official else '',
            'shift_label': SHIFT_LABEL.get(official.shift_type) if official else '',
            'issues': issues, 'blocked': bool(issues), 'editable': member_counts[employee.pk] == 1,
            'candidate': candidate[0] if candidate else None,
        })

    proposed_rooms = defaultdict(list)
    for row in rows:
        if row['bed'] and row['start'] and row['start'] < row['end']:
            proposed_rooms[row['bed'].room_id].append(row)
    for peers in proposed_rooms.values():
        for row in peers:
            bed = row['bed']
            others = [
                other for other in peers if other is not row and intervals_overlap(
                    row['start'], row['end'], other['start'], other['end'],
                )
            ]
            if any(other['bed'].pk == bed.pk for other in others):
                row['issues'].append('В плане на эти даты уже предложена эта койка другому сотруднику.')
                row['blocked'] = True
            if row['shift'] and sum(
                other['shift'] == row['shift'] and other['bed'].block == bed.block for other in others
            ) >= 2:
                row['issues'].append('В плане трое жильцов в одном блоке в одну смену.')
            employee = row['employee']
            if any(
                (other['employee'].sex, employee_settlement_category(other['employee'])) !=
                (employee.sex, employee_settlement_category(employee)) for other in others
            ):
                row['issues'].append('Сверьте пол и категорию жильцов одной комнаты.')
    return rows, unmatched, beds


def _plan_batch(plan, *, lock=False):
    batch = confirmed_roster(plan.watch)
    if batch.arrival_roster_version_id != plan.roster_id:
        raise ValidationError('Список заезда изменился. Обновите подготовительное расселение.')
    if lock:
        still_confirmed = ArrivalRosterVersion.objects.select_for_update().filter(
            pk=plan.roster_id, status=ArrivalRosterVersion.Status.CONFIRMED, superseded_at__isnull=True,
        ).exists()
        if not still_confirmed:
            raise ValidationError('Список заезда изменился. Обновите подготовительное расселение.')
    return batch


def _checkin_url(plan, row):
    token = CHECKIN_PREFIX + signing.dumps([plan.pk, plan.revision, row['employee'].pk], salt=CHECKIN_SALT)
    return reverse('settlement_map') + '?' + urlencode({
        'bed': row['bed'].stable_id, 'arrival_project': token, 'housing_plan': 1,
    })


def housing_checkin_context(token, *, lock=False):
    try:
        plan_id, revision, employee_id = signing.loads(token[len(CHECKIN_PREFIX):], salt=CHECKIN_SALT)
    except signing.BadSignature as error:
        raise ValidationError('Ссылка на подготовительное расселение недействительна.') from error
    moment = timezone.now()
    if lock:
        # Same order as activation and draft edits.
        _lock_calendar()
    plan = _plans().filter(pk=plan_id, revision=revision, activated_at__isnull=False).first()
    if not plan or watch_slots(moment)[2] != plan:
        raise ValidationError('План изменился или вахта завершена. Откройте действующую вахту снова.')
    rows, _, _ = plan_rows(plan, _plan_batch(plan, lock=lock), moment)
    row = next((row for row in rows if row['employee'].pk == employee_id), None)
    today = business_localtime(moment).date()
    if not row or row['blocked'] or row['housed'] or row['arrival'] > today:
        raise ValidationError('Заселение по этой койке пока недоступно. Проверьте план и фактическую карту.')
    return {
        'token': token, 'bed': row['bed'].stable_id, 'name': row['employee'].full_name,
        'subject': f'employee:{employee_id}', 'personnel_number': row['employee'].personnel_number,
        'arrival': today.isoformat(), 'departure': row['departure'].isoformat(),
        'min_arrival': today.isoformat(), 'max_departure': plan.watch.ends_on.isoformat(), 'today': today.isoformat(),
    }


def _lock_calendar():
    list(WatchPeriod.objects.filter(is_active=True, watch_composition__isnull=False)
         .order_by('pk').select_for_update().values_list('pk', flat=True))


def operator_plan(plan, moment):
    if not plan:
        return None
    try:
        batch = _plan_batch(plan)
    except ValidationError as error:
        return {'plan': plan, 'error': ' '.join(error.messages)}
    rows, unmatched, beds = plan_rows(plan, batch, moment)
    today = business_localtime(moment).date()
    by_bed = defaultdict(list)
    for row in rows:
        if row['bed']:
            row['name'] = row['employee'].full_name
            by_bed[row['bed'].stable_id].append(row)
        if plan.activated_at and not row['blocked'] and not row['housed'] and row['arrival'] <= today:
            row['checkin_url'] = _checkin_url(plan, row)
    return {
        'plan': plan, 'rows': rows, 'unmatched': unmatched, 'floors': _plan_floors(beds, by_bed),
        'beds': [(bed.stable_id, bed_address(bed)) for bed in beds],
        'ready': sum(not row['issues'] for row in rows), 'attention': sum(bool(row['issues']) for row in rows),
    }


def _plan_floors(beds, by_bed):
    rooms, floors = defaultdict(list), defaultdict(list)
    for bed in beds:
        rooms[bed.room].append({'label': bed_label(bed), 'people': by_bed[bed.stable_id]})
    for room, cells in rooms.items():
        floors[f'КИС-{room.dormitory.number} · {room.floor} этаж'].append((room, cells))
    return dict(floors)


def _excel_floor_preview(templates, template_id):
    if not template_id or not template_id.isascii() or not template_id.isdecimal() or len(template_id) > 18:
        return None
    template = templates.filter(pk=template_id).first()
    if not template:
        return None
    by_bed = defaultdict(list)
    for row in template.snapshot['entries']:
        by_bed[row['bed_id']].append(row)
    return {'template': template, 'floors': _plan_floors(bed_options(include_unavailable=True), by_bed)}


def watch_map_context(moment, *, excel_template_id=None):
    current, upcoming, active_plan, next_plan, ambiguous = watch_slots(moment)
    excel_templates = SettlementWatchTemplate.objects.filter(EXCEL_TEMPLATES)
    templates = excel_templates
    if upcoming:
        templates = templates.filter(work_date__lt=upcoming.starts_on)
    return {
        'current': current, 'upcoming': upcoming, 'ambiguous': ambiguous,
        'current_title': active_plan.activated_title if active_plan else watch_title(current),
        'next_title': watch_title(upcoming),
        'active': operator_plan(active_plan, moment), 'draft': operator_plan(next_plan, moment),
        'templates': templates.defer('snapshot')[:20] if not next_plan else (),
        'excel_preview': _excel_floor_preview(excel_templates, excel_template_id) if not next_plan else None,
    }


@transaction.atomic
def change_housing_watch(*, action, period_id, revision, template_id, employee_id, bed_code, access, control):
    lock_settlement_write_lease(control_context=control, using='default')
    _lock_calendar()
    moment = timezone.now()
    current, upcoming, active, draft, _ = watch_slots(moment)
    if action == 'activate' and active and active.watch_id == period_id and active.revision == revision + 1:
        return 'current', f'{active.activated_title} уже действует.'
    is_next = bool(upcoming and period_id == upcoming.pk)
    plan = draft if is_next else active if active and active.watch_id == period_id else None
    target = upcoming if is_next else plan.watch if plan else None
    mode = 'next' if is_next else 'current'
    if not target or target.ends_on < production_work_date(moment):
        raise ValidationError('Период изменился или завершился. Откройте актуальную карту.')
    if revision != (plan.revision if plan else 0):
        raise ValidationError('План уже изменился. Проверьте свежую версию.')

    if action == 'prepare':
        template = plan.template if plan else SettlementWatchTemplate.objects.filter(
            EXCEL_TEMPLATES, pk=template_id, work_date__lt=target.starts_on,
        ).first()
        if not template:
            raise ValidationError('Выберите проверенный Excel за прошлую вахту этой бригады.')
        batch = confirmed_roster(target)
        if not roster_members(batch):
            raise ValidationError('В утверждённом списке пока нет сотрудников, готовых к расселению.')
        beds = refreshed_beds(plan, batch, template)
        if not plan:
            WatchHousingPlan.objects.create(
                watch=target, previous_watch=current, roster=batch.arrival_roster_version,
                template=template, beds=beds,
            )
        elif plan.roster_id != batch.arrival_roster_version_id or plan.beds != beds:
            plan.roster_id, plan.beds = batch.arrival_roster_version_id, beds
            plan.revision += 1
            plan.save(update_fields=['roster', 'beds', 'revision'])
        return mode, 'План подготовлен по утверждённому списку заезда.'

    if not plan:
        raise ValidationError('Сначала подготовьте план из Excel.')
    batch = _plan_batch(plan, lock=True)
    if action == 'move':
        rows, _, beds = plan_rows(plan, batch, moment)
        row = next((row for row in rows if row['employee'].pk == employee_id), None)
        if not row or not row['editable'] or row['housed']:
            raise ValidationError('Койку для этой строки сейчас изменить нельзя.')
        if bed_code and bed_code not in {bed.stable_id for bed in beds}:
            raise ValidationError('Выберите доступную койку из жилфонда.')
        key = str(employee_id)
        if plan.beds.get(key) != bed_code:
            plan.beds[key] = bed_code
            plan.revision += 1
            plan.save(update_fields=['beds', 'revision'])
        return mode, 'Койка в плане обновлена.'
    if action == 'activate' and is_next:
        plan.activated_at = moment
        plan.activated_by = access
        plan.activated_title = watch_title(target, batch=batch)
        plan.revision += 1
        plan.save(update_fields=['activated_at', 'activated_by', 'activated_title', 'revision'])
        return 'current', f'{plan.activated_title} действует. Проверьте список «Заселение по плану».'
    raise ValidationError('Действие больше недоступно.')

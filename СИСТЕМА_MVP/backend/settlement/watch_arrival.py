from collections import Counter, defaultdict
from datetime import date, timedelta
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from assignments.models import AssignmentStatus, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment
from assignments.services import equipment_queryset_for_work_role, validate_employee_equipment_organization
from core.production_time import business_localtime, production_day_bounds, production_work_date
from references.models import Equipment
from rotations.employee_watch_profile_changes import resolve_employee_watch_profile
from rotations.models import ArrivalRosterRoutingBatch, ArrivalRosterRoutingRow, ArrivalRosterVersion
from shifts.brigade_phase_calendar import resolve_confirmed_brigade_phase
from shifts.models import WatchPeriod, WatchPeriodBrigadePhaseVersion
from users.models import Employee
from users.schedule_watches import schedule_code_for_document
from users.watch_rules import watch_rules_for_dates, watch_rules_on, watch_seat_for
from users.work_profiles import active_temporary_work_transfer, effective_specialization

from .bed_availability import planned_blocked_bed_ids
from .control import ensure_control_lease
from .intervals import occupancy_overlaps_period
from .models import (
    EmployeeBedOccupancy, PhysicalBed, SettlementResident, SettlementWatchTemplate,
    WatchArrivalApproval, WatchArrivalDraft,
)
from .personnel_categories import employee_settlement_category
from .services import effective_occupancy_at_q
from .temporary_placement import preview_bed_checkin
from .watch_arrival_scope import archive_start_date
from .watch_templates import store_watch_snapshot


TRANSFER_RECEIPTS = '_crew_transfers'


def project_decisions(draft):
    return {key: choice for key, choice in draft.decisions.items() if key != TRANSFER_RECEIPTS}


SOURCE_KIND = 'brigade_watch_archive'
OPPOSITE = {'day': 'night', 'night': 'day'}
SHIFT_LABEL = {'day': 'День', 'night': 'Ночь'}
HOUSING_DATES_ISSUE = 'Даты сотрудника отсутствуют или выходят за границы целевой вахты.'


def archives():
    return SettlementWatchTemplate.objects.filter(snapshot__source_kind=SOURCE_KIND)


def confirmed_roster(period):
    batches = list(ArrivalRosterRoutingBatch.objects.filter(
        watch_period=period, arrival_roster_version__status=ArrivalRosterVersion.Status.CONFIRMED,
        arrival_roster_version__superseded_at__isnull=True,
        arrival_roster_version__confirmed_by_access__role__code='timekeeper',
    ).select_related('arrival_roster_version')[:2])
    if len(batches) != 1:
        raise ValidationError('Требуется одна актуальная версия списка заезда, утверждённая табельщиком.')
    return batches[0]


def brigade_rows(batch, schedule_id, brigade):
    composition = batch.watch_period.watch_composition_id
    for row in batch.rows.filter(employee__isnull=False).select_related('employee'):
        profile = row.employee
        if profile.is_active and profile.status == Employee.Status.ACTIVE:
            profile = resolve_employee_watch_profile(employee_id=row.employee_id, watch_period_id=batch.watch_period_id)
        if (profile.work_schedule_id, profile.brigade_number, profile.watch_composition_id) == (schedule_id, brigade, composition):
            yield row


def validate_employee_schedule_correction(employee, schedule, brigade):
    """Serialize a baseline correction with project approval for this employee's arrival periods."""
    key = str(employee.pk)
    periods = ArrivalRosterRoutingRow.objects.filter(employee=employee).values('batch__watch_period_id')
    list(WatchPeriod.objects.select_for_update().filter(pk__in=periods).order_by('pk').values_list('pk', flat=True))
    old_or_new = Q(work_schedule_id=employee.work_schedule_id, brigade_number=employee.brigade_number)
    if schedule and brigade:
        old_or_new |= Q(work_schedule=schedule, brigade_number=brigade)
    affected = Q(rows__has_key=key) | (
        old_or_new & Q(roster__routing_batch__rows__employee=employee,
                       target__watch_composition_id=employee.watch_composition_id)
    )
    if (archives().filter(snapshot__entries__has_key=key).exists()
            or WatchArrivalApproval.objects.filter(rows__has_key=key).exists()
            or WatchArrivalDraft.objects.filter(affected).filter(
                Q(approved_at__isnull=False) | Q(approvals__isnull=False) | ~Q(decisions={})
            ).exists()):
        raise ValidationError(
            'Исходный профиль использован в архиве или проекте заезда. '
            'Оформите изменение с нужного периода у Табельщика и сверьте проект.',
            code='schedule_correction',
        )


def phase(period, schedule_id, brigade):
    return resolve_confirmed_brigade_phase(
        watch_period_id=period.pk, work_schedule_id=schedule_id, brigade_number=brigade,
    )


@transaction.atomic
def capture_archive(*, period, schedule_id, brigade, access, temporary_slots):
    ensure_control_lease()
    period = WatchPeriod.objects.select_for_update().get(pk=period.pk)
    moment = timezone.now()
    day = production_work_date(moment)
    if not period.watch_composition_id or not period.starts_on <= day <= period.ends_on:
        raise ValidationError('Для снимка выберите текущую календарную вахту с составом.')
    batch = confirmed_roster(period)
    source_phase = phase(period, schedule_id, brigade)
    if source_phase.phase not in OPPOSITE:
        raise ValidationError('Бригада на межвахте.')
    members = {}
    for row in brigade_rows(batch, schedule_id, brigade):
        if row.participation_snapshot.get('participation_status') not in ('arriving', 'additional', 'extended'):
            continue
        if row.employee_id in members:
            raise ValidationError('В исходном списке есть повторяющиеся сотрудники.')
        members[row.employee_id] = row
    if not members:
        raise ValidationError('В утверждённом списке нет сотрудников выбранной бригады и графика.')
    stays = defaultdict(list)
    for stay in EmployeeBedOccupancy.objects.filter(
        effective_occupancy_at_q(moment), resident__employee_id__in=members,
    ).select_related('resident', 'physical_bed'):
        stays[stay.resident.employee_id].append(stay)
    work = defaultdict(list)
    bounded = EquipmentAssignment.objects.filter(
        watch_period=period, employee_id__in=members, status=AssignmentStatus.ACCEPTED,
    )
    bounded_workers = set(bounded.values_list('employee_id', flat=True))
    for assignment in bounded.within_watch(moment).filter(assigned_at__lte=moment).filter(
        Q(ended_at__isnull=True) | Q(ended_at__gt=moment),
    ).select_related('equipment', 'source_crew_plan_slot'):
        slot = assignment.source_crew_plan_slot
        work[assignment.employee_id].append({
            'slot': slot.pk, 'plan': slot.plan_id, 'role': assignment.role_id,
            'equipment': assignment.equipment_id, 'machine': assignment.equipment.garage_number,
            'shift': assignment.shift_type, 'temporary': slot.pk in temporary_slots or bool(
                active_temporary_work_transfer(members[assignment.employee_id].employee, as_of=day)
            ),
        })
    slots = CrewPlanSlot.objects.filter(plan__status=CrewPlanStatus.PUBLISHED, plan__work_date=day).filter(
        Q(employee_id__in=members) | Q(secondary_employee_id__in=members) | Q(reported_employee_id__in=members),
    ).select_related('equipment', 'plan')
    for slot in slots:
        for employee_id, primary in ((slot.employee_id, True), (slot.secondary_employee_id, False), (slot.reported_employee_id, False)):
            if employee_id not in members or (primary and employee_id in bounded_workers):
                continue
            employee = members[employee_id].employee
            work[employee_id].append({
                'slot': slot.pk, 'plan': slot.plan_id, 'role': slot.plan.role_id,
                'equipment': slot.equipment_id, 'machine': slot.equipment.garage_number, 'shift': slot.shift_type,
                'temporary': not primary or slot.pk in temporary_slots or bool(active_temporary_work_transfer(employee, as_of=day)),
            })
    if temporary_slots - {place['slot'] for places in work.values() for place in places}:
        raise ValidationError('Указано временное место из другой бригады или даты.')
    entries = {}
    for pk, member in members.items():
        stay = stays[pk][0] if len(stays[pk]) == 1 else None
        entries[str(pk)] = {
            'name': member.employee.full_name,
            'bed': stay.physical_bed.stable_id if stay else '',
            'occupancy': stay.pk if stay else None,
            'housing_shift': stay.work_shift if stay else '',
            'housing_start': stay.starts_at.isoformat() if stay else '',
            'housing_end': stay.ends_at.isoformat() if stay and stay.ends_at else '',
            'work': work[pk],
        }
    signed = WatchPeriodBrigadePhaseVersion.objects.select_related('work_schedule').get(pk=source_phase.version_id)
    watch_seat = watch_seat_for(watch_rules_on(period.starts_on), _source_schedule_code(signed), brigade)
    snapshot = {
        'source_kind': SOURCE_KIND, 'schema_version': 1, 'entries': entries,
        'schedule': schedule_id, 'brigade': brigade, 'roster': batch.arrival_roster_version_id,
        'composition': period.watch_composition_id,
        'starts': period.starts_on.isoformat(), 'ends': period.ends_on.isoformat(),
        'phase': source_phase.phase, 'phase_version': source_phase.version_id, 'watch_seat': watch_seat,
    }
    name = f'{period.name} · бригада {brigade}'[:128]
    return store_watch_snapshot(snapshot, name, day, moment, period, access)[0]


def _source_schedule_code(version):
    designation = version.source_snapshot['schedule']['designation']
    return schedule_code_for_document(version.work_schedule.code, designation)


def _source_matches_watch(data, source_code, target_code, target, brigade):
    source_day = archive_start_date(data.get('starts'))
    if source_day is None:
        return False
    rules = watch_rules_for_dates([source_day, target.starts_on])
    source_seat = (data['watch_seat'] if 'watch_seat' in data
                   else watch_seat_for(rules[source_day], source_code, data['brigade']))
    target_seat = watch_seat_for(rules[target.starts_on], target_code, brigade)
    return bool(target_seat) and source_seat == target_seat


def _same_schedule_archive(queryset, target, target_code, brigade):
    candidate = queryset.first()
    if candidate is None:
        return None
    data = candidate.snapshot
    signed = WatchPeriodBrigadePhaseVersion.objects.filter(
        pk=data.get('phase_version'), watch_period_id=candidate.watch_period_id, work_schedule_id=data.get('schedule'),
        confirmed_at__isnull=False,
    ).select_related('work_schedule').first()
    if signed and _source_schedule_code(signed) == target_code and _source_matches_watch(
        data, target_code, target_code, target, brigade,
    ):
        return candidate
    return None


def latest_archive(target, schedule_id, brigade, *, batch, target_phase):
    earlier = archives().filter(
        snapshot__composition=target.watch_composition_id, snapshot__ends__lt=target.starts_on.isoformat(),
    ).order_by('-snapshot__ends', '-saved_at', '-pk')
    exact = earlier.filter(snapshot__schedule=schedule_id, snapshot__brigade=brigade)
    official = WatchPeriodBrigadePhaseVersion.objects.select_related('work_schedule').get(pk=target_phase.version_id)
    target_code = _source_schedule_code(official)
    if target_code != 'schedule_12':
        return _same_schedule_archive(exact, target, target_code, brigade)

    # With a legacy №12/1 recorded under the №12 ID even an exact key can describe the opposite watch.
    previous = list(WatchPeriod.objects.filter(
        watch_composition_id=target.watch_composition_id, ends_on__lt=target.starts_on,
    ).order_by('-ends_on', '-starts_on', '-pk')[:2])
    if not previous:
        return None
    if len(previous) == 2 and previous[0].ends_on == previous[1].ends_on:
        raise ValidationError('Для прошлого заезда найдено два периода. Сверьте календарные периоды у Табельщика.')
    period = previous[0]
    rules = watch_rules_for_dates([period.starts_on, target.starts_on])
    target_seat = watch_seat_for(rules[target.starts_on], target_code, brigade)
    if not target_seat:
        raise ValidationError('Для бригады не определена вахта на дату заезда. Сверьте правила с администратором.')
    members = None
    versions = {version.pk: version for version in period.brigade_phase_versions.filter(
        status=WatchPeriodBrigadePhaseVersion.Status.CONFIRMED,
    ).select_related('work_schedule')}
    candidates = {}
    seen = set()
    for archive in earlier.filter(watch_period=period):
        data = archive.snapshot
        key = (data['schedule'], data['brigade'])
        if key in seen:
            continue
        seen.add(key)
        version = versions.get(data['phase_version'])
        if not version or version.work_schedule_id != data['schedule']:
            continue
        if data['starts'] != period.starts_on.isoformat() or data['ends'] != period.ends_on.isoformat():
            continue
        source_code = _source_schedule_code(version)
        old_seat = (data['watch_seat'] if 'watch_seat' in data
                    else watch_seat_for(rules[period.starts_on], source_code, data['brigade']))
        if old_seat != target_seat:
            continue
        if source_code == 'schedule_12' and key == (schedule_id, brigade):
            candidates[key] = archive
        elif (source_code == 'schedule_12_1_2026'
              and OPPOSITE.get(data['phase']) == target_phase.phase):
            source_phase = phase(period, data['schedule'], data['brigade'])
            if source_phase.version_id != version.pk or source_phase.phase != data['phase']:
                continue
            if members is None:
                members = {
                    str(row.employee_id) for row in brigade_rows(batch, schedule_id, brigade)
                    if row.participation_snapshot.get('participation_status') in ('arriving', 'additional')
                    and row.route_state in (ArrivalRosterRoutingRow.RouteState.TO_DEPUTY, ArrivalRosterRoutingRow.RouteState.TO_CLERK)
                }
            if members.intersection(data['entries']):
                candidates[key] = archive
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    if len(candidates) > 1:
        raise ValidationError('Для этой бригады подходят несколько архивов прошлого заезда. '
                              'Сверьте составы и оформите расстановку вручную.')
    if not seen:
        # A skipped archive capture does not break an ordinary №12 succession. Never
        # substitute an older №12/1 archive: the transition needs the immediately preceding cohort.
        native_versions = [
            version.pk for version in WatchPeriodBrigadePhaseVersion.objects.filter(
                work_schedule_id=schedule_id, status=WatchPeriodBrigadePhaseVersion.Status.CONFIRMED,
                watch_period__watch_composition_id=target.watch_composition_id, watch_period__ends_on__lt=target.starts_on,
            ).select_related('work_schedule') if _source_schedule_code(version) == 'schedule_12'
        ]
        native = _same_schedule_archive(exact.filter(snapshot__phase_version__in=native_versions), target, target_code, brigade)
        if native is not None:
            return native
    raise ValidationError('Нет подтверждённого архива прошлого заезда для этой бригады. '
                          'Сверьте график, бригаду и состав заезда с Табельщиком или оформите расстановку вручную.')


def _project_archive(target, batch, target_phase, draft=None):
    if draft:
        source = draft.source
        signed = WatchPeriodBrigadePhaseVersion.objects.select_related('work_schedule').in_bulk(
            [source.snapshot['phase_version'], target_phase.version_id],
        )
        source_version = signed.get(source.snapshot['phase_version'])
        target_version = signed.get(target_phase.version_id)
        if source_version is None or target_version is None:
            raise ValidationError('Версия календаря проекта не найдена. Сверьте архив с Табельщиком.')
        old_code, new_code = _source_schedule_code(source_version), _source_schedule_code(target_version)
        if not _source_matches_watch(source.snapshot, old_code, new_code, target, target_phase.brigade_number):
            raise ValidationError('Исходная и целевая бригады относятся к разным вахтам или не распределены. '
                                  'Требуется повторная сверка проекта.')
        if (old_code == new_code and (source.snapshot['schedule'], source.snapshot['brigade'])
                == (target_phase.work_schedule_id, target_phase.brigade_number)):
            return source
    candidate = latest_archive(target, target_phase.work_schedule_id, target_phase.brigade_number,
                               batch=batch, target_phase=target_phase)
    if candidate is None:
        raise ValidationError('Нет архивного снимка предыдущей вахты этой бригады.')
    if draft and candidate.pk != draft.source_id:
        raise ValidationError('По списку заезда изменился исходный архив. Сверьте прежнее решение '
                              'с Табельщиком и оформите расстановку вручную.')
    return candidate


def _equipment_issue(equipment_id, employee, role_id, shift, date_from, date_until, *, allow_published_match=False):
    equipment = Equipment.objects.filter(pk=equipment_id, is_active=True, equipment_type__is_active=True).first()
    if not equipment:
        return 'Техника недоступна.'
    published = CrewPlanSlot.objects.filter(
        plan__status=CrewPlanStatus.PUBLISHED, plan__work_date__range=(date_from, date_until),
    )
    occupied = published.filter(equipment_id=equipment_id, shift_type=shift).filter(
        Q(employee__isnull=False) | Q(secondary_employee__isnull=False) | Q(reported_employee__isnull=False),
    )
    if allow_published_match:
        occupied = occupied.exclude(employee=employee)
        other_place = published.filter(
            Q(employee=employee) | Q(secondary_employee=employee) | Q(reported_employee=employee),
        ).exclude(equipment_id=equipment_id, shift_type=shift, employee=employee)
        if other_place.exists():
            return 'Сотрудник уже назначен в опубликованной расстановке на другое место.'
    if occupied.exists():
        return 'Это место уже занято в опубликованной расстановке на даты заезда.'
    start, _ = production_day_bounds(date_from)
    _, end = production_day_bounds(date_until)
    active_watch = EquipmentAssignment.objects.within_watch(start).filter(
        watch_period__isnull=False, status=AssignmentStatus.ACCEPTED, assigned_at__lt=end,
    ).filter(Q(ended_at__isnull=True) | Q(ended_at__gt=start))
    overlapping = active_watch.filter(Q(employee=employee) | Q(equipment_id=equipment_id, shift_type=shift))
    if allow_published_match:
        overlapping = overlapping.exclude(employee=employee, equipment_id=equipment_id, shift_type=shift)
    if overlapping.exists():
        return 'Назначение пересекается с действующей расстановкой вахты.'
    specialization = effective_specialization(employee, as_of=date_from, infer_from_position=True)
    if not specialization or (role_id is not None and specialization.access_role_id != role_id):
        return 'Действующая специализация не подтверждает это рабочее место.'
    if not equipment_queryset_for_work_role(specialization.access_role.code).filter(pk=equipment.pk).exists():
        return 'Тип техники не соответствует рабочей роли.'
    try:
        validate_employee_equipment_organization(employee, equipment)
    except ValidationError as error:
        return ' '.join(error.messages)
    return ''


def _placement_issue(source, employee, source_phase, target_phase, date_from, date_until, *, allow_published_match=False):
    if source['temporary']:
        return 'В прошлом заезде была временная подмена.'
    shift = OPPOSITE.get(source['shift'])
    if not shift or source['shift'] != source_phase or target_phase.phase != shift:
        return 'Противоположная смена расходится с подтверждённым графиком.'
    return _equipment_issue(source['equipment'], employee, source['role'], shift, date_from, date_until,
                            allow_published_match=allow_published_match)


def _rows(source, target, batch, target_phase, decisions, *, allow_published_match=False):
    result = {}
    previous = source.snapshot['entries']
    brigade = target_phase.brigade_number
    schedule = target_phase.work_schedule_id
    members = defaultdict(list)
    successors = {person: key for key, person in decisions.items() if isinstance(person, str)}
    for item in brigade_rows(batch, schedule, brigade):
        members[str(item.employee_id)].append(item)
    missing_names = dict(Employee.objects.filter(pk__in=decisions.keys() - previous.keys() - members.keys())
                         .values_list('pk', 'full_name'))
    for key in sorted(previous.keys() | members.keys() | decisions.keys(), key=int):
        old = previous.get(key)
        records = members[key]
        member = records[0] if len(records) == 1 else None
        employee = member.employee if member else None
        participation = member.participation_snapshot.get('participation_status') if member else ''
        dates = member.dates_snapshot if member else {}
        arrival = date.fromisoformat(dates['arrival_on']) if dates.get('arrival_on') else None
        departure = date.fromisoformat(dates['departure_on']) if dates.get('departure_on') else None
        dismissed = Employee.objects.filter(pk=int(key), status=Employee.Status.DISMISSED).exists()
        early_night = target_phase.phase == 'night' and arrival == target.starts_on - timedelta(days=1)
        item = {'name': employee.full_name if employee else (old or {}).get('name', missing_names.get(int(key), f'Сотрудник №{key}')),
                'equipment': None, 'shift': '', 'bed': '', 'issue': '',
                'newcomer': not old and bool(member), 'dismissed': dismissed,
                'arrival': arrival.isoformat() if arrival else '', 'departure': departure.isoformat() if departure else ''}
        if early_night:
            item['early_night'] = True
        decision = decisions.get(key)
        manual = decision.get('equipment') if isinstance(decision, dict) else None
        replacement = decision if isinstance(decision, str) else None
        if dismissed:
            item['issue'] = 'Уволен. Постоянная замена требует решения заместителя.'
        elif len(records) > 1:
            item['issue'] = 'В списке заезда несколько строк с этим ID.'
        elif not member or participation not in ('arriving', 'additional'):
            item['issue'] = 'Не подтверждён приезд. Место не освобождается для постоянной замены.'
        elif member.route_state == ArrivalRosterRoutingRow.RouteState.REVIEW_REQUIRED:
            item['issue'] = 'Строка списка заезда требует проверки перед назначением.'
        elif member.route_state == ArrivalRosterRoutingRow.RouteState.TO_CLERK and (decision or (old and old['work'])):
            item['issue'] = 'Направлен непосредственно к делопроизводителю.'
        elif not employee.is_active or employee.status != Employee.Status.ACTIVE:
            item['issue'] = 'Карточка сотрудника неактивна.'
        elif not arrival or not departure or not max(arrival, target.starts_on) <= departure <= target.ends_on or (
            arrival < target.starts_on and not early_night
        ):
            item['issue'] = HOUSING_DATES_ISSUE
        elif arrival > target.starts_on:
            item['issue'] = 'Заезжает позже начала вахты. Требуется сверка.'
        elif manual:
            shift = target_phase.phase
            item['issue'] = (_equipment_issue(manual, employee, None, shift, max(arrival, target.starts_on), departure,
                                              allow_published_match=allow_published_match)
                             if shift in SHIFT_LABEL else 'Для бригады не подтверждена рабочая смена.')
            if not item['issue']:
                item.update(equipment=manual, machine=Equipment.objects.get(pk=manual).garage_number,
                            shift=SHIFT_LABEL[shift], work_shift=shift)
        elif not old and not replacement:
            item['issue'] = 'Сотрудника нет в архиве прошлой вахты. Заместителю нужно назначить технику вручную.'
        else:
            base = previous.get(replacement) if replacement else old
            if not base or (replacement and not Employee.objects.filter(pk=replacement, status=Employee.Status.DISMISSED).exists()):
                item['issue'] = 'Предшественник для ручной замены больше не подтверждён.'
            elif len(base['work']) != 1:
                item['issue'] = 'Нет одного подтверждённого рабочего места в архиве.'
            else:
                work = base['work'][0]
                item['candidate'] = work['machine']
                item['issue'] = _placement_issue(work, employee, source.snapshot['phase'], target_phase,
                                                 max(arrival, target.starts_on), departure,
                                                 allow_published_match=allow_published_match)
                if not item['issue']:
                    item.update(equipment=work['equipment'], machine=work['machine'],
                                shift=SHIFT_LABEL[target_phase.phase], work_shift=target_phase.phase,
                                bed=base['bed'], predecessor=replacement)
        result[key] = item
    counts = Counter((row['equipment'], row['shift']) for row in result.values() if row['equipment'])
    other_projects = WatchArrivalDraft.objects.filter(
        approved_at__isnull=False, target__starts_on__lte=target.ends_on, target__ends_on__gte=target.starts_on,
    ).exclude(target=target, work_schedule_id=schedule, brigade_number=brigade)
    other_rows = [item for project in other_projects.values_list('rows', flat=True) for item in project.values()
                  if item['equipment']]
    for row in result.values():
        if not row['equipment']:
            continue
        issue = ''
        if counts[row['equipment'], row['shift']] > 1:
            issue = 'На это рабочее место претендует несколько сотрудников.'
        elif any(item['equipment'] == row['equipment'] and item['shift'] == row['shift']
                 and item['arrival'] <= row['departure'] and row['arrival'] <= item['departure'] for item in other_rows):
            issue = 'Рабочее место занято в другом утверждённом проекте заезда.'
        if issue:
            row.update(equipment=None, bed='', issue=issue)
    for predecessor, successor in successors.items():
        if result.get(predecessor, {}).get('dismissed') and result.get(successor, {}).get('equipment'):
            result[predecessor]['issue'] = f'Уволен. Место предложено сотруднику {result[successor]["name"]}.'
    for key in decisions:
        if not result[key]['equipment']:
            result[key]['manual_conflict'] = True
    return result


def _record_approval(draft):
    WatchArrivalApproval.objects.get_or_create(draft=draft, revision=draft.revision, defaults={
        'roster_id': draft.roster_id, 'rows': draft.rows, 'decisions': project_decisions(draft),
        'approved_by_id': draft.approved_by_id, 'approved_at': draft.approved_at,
    })


@transaction.atomic
def prepare_draft(*, target_id, schedule_id, brigade, actor=None, draft_id=None, revision=None,
                  replacement=None, manual_equipment=None, clear_decision=None, approve=False, revise=False):
    if approve:
        ensure_control_lease()
    target = WatchPeriod.objects.select_for_update().get(pk=target_id)
    if not target.is_active or target.starts_on <= production_work_date():
        raise ValidationError('Проект можно менять только до начала целевой вахты.')
    draft = WatchArrivalDraft.objects.filter(target=target, work_schedule_id=schedule_id, brigade_number=brigade).first()
    if revise and draft and draft.pk == draft_id and not draft.approved_at and draft.approvals.filter(revision=revision).exists():
        return draft
    if draft_id is not None and (not draft or draft.pk != draft_id or draft.revision != revision):
        raise ValidationError('Проект уже изменился. Откройте свежую версию.')
    if draft and draft.approved_at and draft_id is None:
        return draft
    was_approved = bool(draft and draft.approved_at)
    if was_approved and not revise:
        raise ValidationError('Проект уже утверждён.')
    if revise and not was_approved:
        raise ValidationError('Пересмотр доступен для утверждённой версии.')
    batch = confirmed_roster(target)
    target_phase = phase(target, schedule_id, brigade)
    source = _project_archive(target, batch, target_phase, draft)
    previous_decisions = project_decisions(draft) if draft else {}
    decisions = previous_decisions.copy()
    if clear_decision and clear_decision in decisions:
        del decisions[clear_decision]
    if replacement or manual_equipment:
        newcomer, predecessor = replacement or manual_equipment
        if newcomer in source.snapshot['entries'] or not (draft.rows.get(newcomer) or {}).get('newcomer'):
            raise ValidationError('Для замены выберите сотрудника из этого списка.')
        if not batch.rows.filter(
            employee_id=newcomer, route_state=ArrivalRosterRoutingRow.RouteState.TO_DEPUTY,
        ).exists():
            raise ValidationError('Сотрудник не направлен на расстановку техники в действующем списке заезда.')
        if manual_equipment:
            equipment_id = predecessor
            if not Equipment.objects.filter(pk=equipment_id, is_active=True).exists():
                raise ValidationError('Выберите действующую технику.')
            if any(place['equipment'] == equipment_id for row in source.snapshot['entries'].values() for place in row['work']):
                raise ValidationError('Для места из архива укажите конкретного предшественника в форме постоянной замены.')
            decisions[newcomer] = {'equipment': equipment_id}
        elif not predecessor:
            decisions.pop(newcomer, None)
        else:
            old = source.snapshot['entries'].get(predecessor)
            if (not old or len(old['work']) != 1 or old['work'][0]['temporary']
                    or not Employee.objects.filter(pk=predecessor, status=Employee.Status.DISMISSED).exists()):
                raise ValidationError('Выберите постоянное рабочее место уволенного сотрудника этой бригады.')
            if any(owner != newcomer and person == predecessor for owner, person in decisions.items()):
                raise ValidationError('Это постоянное место уже выбрано для другого сотрудника.')
            decisions[newcomer] = predecessor
    rows = _rows(source, target, batch, target_phase, decisions)
    if revise and draft.roster_id == batch.arrival_roster_version_id and rows == draft.rows:
        return draft
    if approve and (not draft or rows != draft.rows or draft.roster_id != batch.arrival_roster_version_id):
        raise ValidationError('Входные данные изменились. Пересчитайте проект перед утверждением.')
    if approve and not any(row['equipment'] for row in rows.values()):
        raise ValidationError('В проекте нет проверенных назначений.')
    if approve and any(row.get('manual_conflict') for row in rows.values()):
        raise ValidationError('Разберите конфликтные ручные решения перед утверждением.')
    if not draft:
        return WatchArrivalDraft.objects.create(
            source=source, target=target, work_schedule_id=schedule_id, brigade_number=brigade,
            roster=batch.arrival_roster_version, rows=rows,
        )
    if approve:
        draft.approved_at = timezone.now()
        draft.approved_by = actor
    if revise:
        _record_approval(draft)
        draft.approved_at = draft.approved_by = None
    if approve or rows != draft.rows or decisions != previous_decisions or draft.roster_id != batch.arrival_roster_version_id:
        if TRANSFER_RECEIPTS in draft.decisions:
            decisions[TRANSFER_RECEIPTS] = draft.decisions[TRANSFER_RECEIPTS]
        draft.rows, draft.decisions, draft.roster = rows, decisions, batch.arrival_roster_version
        draft.revision += 1
        draft.save()
    if approve:
        _record_approval(draft)
    return draft


def validate_approved_project(draft):
    if not draft.approved_at or not draft.target.is_active:
        raise ValidationError('Откройте актуальный утверждённый проект заезда.')
    batch = confirmed_roster(draft.target)
    if batch.arrival_roster_version_id != draft.roster_id:
        raise ValidationError('Утверждённый список изменился. Требуется повторная сверка проекта.')
    current_phase = phase(draft.target, draft.work_schedule_id, draft.brigade_number)
    source = _project_archive(draft.target, batch, current_phase, draft)
    if _rows(source, draft.target, batch, current_phase, project_decisions(draft),
             allow_published_match=True) != draft.rows:
        raise ValidationError('Расстановка, график или состав изменились. Требуется повторная сверка проекта.')


def housing_suggestions(draft):
    if not draft.approved_at:
        return []
    validate_approved_project(draft)
    results = []
    proposed = defaultdict(list)
    proposed_rooms = defaultdict(list)
    now = timezone.now()
    for key, row in draft.rows.items():
        if not row['equipment']:
            previous = draft.source.snapshot['entries'].get(key, {})
            if not previous.get('bed') or row['issue'] != HOUSING_DATES_ISSUE:
                continue
            arrival = date.fromisoformat(row['arrival']) if row['arrival'] else None
            departure = date.fromisoformat(row['departure']) if row['departure'] else None
            if (arrival and departure or
                    arrival and not (draft.target.starts_on <= arrival <= draft.target.ends_on or row.get('early_night')) or
                    departure and not draft.target.starts_on <= departure <= draft.target.ends_on):
                continue
            row = {**row, 'bed': previous['bed'], 'housing_dates_required': True}
        bed_code = row['bed']
        issue = ''
        address = map_url = ''
        try:
            if not bed_code:
                raise ValidationError('В архиве нет однозначной койки. Выберите место вручную.')
            bed = PhysicalBed.objects.select_related('room__dormitory').get(stable_id=bed_code)
            room = bed.room
            dormitory = room.dormitory
            address = f'КИС-{dormitory.number} · {room.floor} этаж · комната {room.number} · {bed.get_block_display()}{bed.position}'
            if dormitory.number in ('5', '6') and dormitory.kind == dormitory.Kind.OWN:
                map_url = reverse('settlement_map') + '?' + urlencode({'bed': bed_code})
            if not bed.room.dormitory.is_active:
                raise ValidationError('Общежитие недоступно.')
            resident = SettlementResident.objects.get(employee_id=key, status=SettlementResident.Status.ACTIVE)
            if bed.pk in planned_blocked_bed_ids(bed_ids=[bed.pk]):
                raise ValidationError('Койка в резерве или подготовлена для другого приезда.')
            if row['arrival'] and row['departure']:
                arrival = date.fromisoformat(row['arrival'])
                start = now if arrival == business_localtime(now).date() else production_day_bounds(arrival)[0]
                end, _ = production_day_bounds(date.fromisoformat(row['departure']))
                preview_bed_checkin(resident=resident, bed_stable_id=bed_code, starts_at=start, ends_at=end,
                                    confirm_itr=False, basis='')
                proposed[bed.room_id, bed.block].append((len(results), start, end))
                proposed_rooms[bed.room_id].append((len(results), start, end, resident.employee.sex,
                                                    employee_settlement_category(resident.employee)))
        except ValidationError as error:
            issue = ' '.join(error.messages)
        except (PhysicalBed.DoesNotExist, SettlementResident.DoesNotExist):
            issue = 'В жилфонде отсутствует койка или карточка жильца.'
        results.append({**row, 'employee_id': key, 'housing_issue': issue, 'bed_address': address, 'map_url': map_url})
    counts = Counter(row['bed'] for row in results if row['bed'])
    for row in results:
        if row['bed'] and counts[row['bed']] > 1:
            row['housing_issue'] = 'В проекте несколько сотрудников претендуют на эту койку.'
    for (room_id, block), candidates in proposed.items():
        existing = list(EmployeeBedOccupancy.objects.filter(
            physical_bed__room_id=room_id, physical_bed__block=block,
            replaced_by_application__isnull=True, replaced_by_occupancy__isnull=True,
        ))
        for index, start, end in candidates:
            row = results[index]
            shift = row['work_shift']
            others = sum(1 for peer, begins, finishes in candidates
                         if peer != index and results[peer]['work_shift'] == shift and begins < end and start < finishes)
            overlapping = [stay for stay in existing if occupancy_overlaps_period(occupancy=stay, starts_at=start, ends_at=end)]
            same_or_unknown = sum(1 for stay in overlapping if stay.work_shift in (shift, '', None))
            if not row['housing_issue'] and others + same_or_unknown >= 2:
                row['housing_issue'] = 'В этом блоке возможно трое в одну смену. Проверьте даты и смены жильцов.'
    for proposals in proposed_rooms.values():
        for index, start, end, sex, category in proposals:
            if not results[index]['housing_issue'] and any(
                peer != index and begins < end and start < finishes and (sex != peer_sex or category != peer_category)
                for peer, begins, finishes, peer_sex, peer_category in proposals
            ):
                results[index]['housing_issue'] = 'В проекте пересекаются несовместимые заселения в одну комнату.'
    return results

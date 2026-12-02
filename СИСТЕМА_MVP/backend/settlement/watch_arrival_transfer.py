"""Transfer approved proposals through the existing crew and check-in workflows."""

from datetime import timedelta
from urllib.parse import urlencode

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from assignments.models import CrewPlan, CrewPlanStatus
from assignments.off_equipment import validate_off_equipment_assignment
from assignments.services import (
    _locked_deputy_publish_access, get_or_create_crew_draft, update_crew_draft_slot,
    validate_other_crew_bookings,
)
from core.production_time import business_localtime, production_work_date
from shifts.models import WatchPeriod
from users.models import Employee
from users.work_profiles import effective_specialization

from .bed_availability import planned_blocked_bed_ids
from .models import PhysicalBed, WatchArrivalDraft
from .watch_arrival import TRANSFER_RECEIPTS, housing_suggestions, validate_approved_project


CHECKIN_SALT = 'watch-arrival-checkin'


def _approved_revision(project_id, revision, *, lock=False):
    projects = WatchArrivalDraft.objects.select_related('source', 'target')
    draft = projects.filter(pk=project_id).first()
    if not draft:
        raise ValidationError('Проект заезда не найден.')
    if lock:
        # Approval and roster replacement use the same period lock.
        WatchPeriod.objects.select_for_update().get(pk=draft.target_id)
        draft = projects.select_for_update(of=('self',)).get(pk=draft.pk)
    if draft.revision != revision or not draft.approved_at:
        raise ValidationError('Проект заезда изменился. Откройте актуальную утверждённую версию.')
    return draft


def default_transfer_date(draft):
    return max(production_work_date(), draft.target.starts_on)


def _crew_rows(draft, work_date):
    if not default_transfer_date(draft) <= work_date <= draft.target.ends_on:
        raise ValidationError('Выберите незавершённые производственные сутки внутри целевой вахты.')
    validate_approved_project(draft)
    rows = []
    for key, row in draft.rows.items():
        if not row['equipment'] or not row['arrival'] <= work_date.isoformat() <= row['departure']:
            continue
        employee = Employee.objects.get(pk=key)
        specialization = effective_specialization(employee, as_of=work_date, infer_from_position=True)
        if not specialization:
            raise ValidationError(f'{employee.full_name}: специализация на выбранную дату не подтверждена.')
        role = specialization.access_role
        rows.append((role, employee, row))
    if not rows:
        raise ValidationError('На выбранную дату в проекте нет готовых назначений.')
    return sorted(rows, key=lambda item: (item[0].pk, item[1].pk))


def _check_transfer_slot(plan, employee, row):
    slot = plan.slots.filter(equipment_id=row['equipment'], shift_type=row['work_shift']).first()
    if not slot:
        raise ValidationError(f"{row['machine']} · {row['shift']}: место отсутствует в черновике расстановки.")
    if slot.employee_id == employee.pk:
        return False
    if any((slot.employee_id, slot.secondary_employee_id, slot.reported_employee_id,
            slot.baseline_employee_id, slot.baseline_secondary_employee_id, slot.baseline_reported_employee_id)):
        raise ValidationError(f"{row['machine']} · {row['shift']}: место уже занято или было изменено в черновике.")
    booked = Q(employee=employee) | Q(secondary_employee=employee) | Q(reported_employee=employee)
    if plan.slots.filter(booked).exists():
        raise ValidationError(f'{employee.full_name}: в черновике уже выбрано другое рабочее место.')
    validate_other_crew_bookings(plan, [employee.pk])
    return True


def _check_crew_date(role, employee, work_date):
    if CrewPlan.objects.filter(role=role, work_date=work_date, status=CrewPlanStatus.PUBLISHED).exists():
        raise ValidationError(f'{role.name}: расстановка на эту дату уже опубликована.')
    validate_off_equipment_assignment(work_date, [employee.pk])


def _placement_links(plans, work_date):
    path = reverse('deputy_mining_manager_placement')
    return [(role.name, path + '?' + urlencode({'role': role.code, 'date': work_date.isoformat()}))
            for role in plans]


def crew_transfer_preview(draft, work_date):
    receipt = draft.decisions.get(TRANSFER_RECEIPTS, {}).get(work_date.isoformat())
    if receipt:
        plans = CrewPlan.objects.filter(pk__in=receipt['plans'], status=CrewPlanStatus.DRAFT).select_related('role')
        return _placement_links([plan.role for plan in plans], work_date)
    for role, employee, row in _crew_rows(draft, work_date):
        _check_crew_date(role, employee, work_date)
        plan = CrewPlan.objects.filter(role=role, work_date=work_date, status=CrewPlanStatus.DRAFT).first()
        if plan:
            _check_transfer_slot(plan, employee, row)
    return []


@transaction.atomic
def transfer_crew_drafts(*, project_id, revision, work_date, access, brigades):
    draft = _approved_revision(project_id, revision, lock=True)
    actor, access = _locked_deputy_publish_access(actor_access=access, actor=access.employee)
    if str(draft.brigade_number) not in brigades:
        raise ValidationError('Нет доступа к проекту этой бригады.')
    validate_approved_project(draft)
    key = work_date.isoformat()
    receipts = draft.decisions.get(TRANSFER_RECEIPTS, {})
    if key in receipts:
        ids = receipts[key]['plans']
        plans = list(CrewPlan.objects.filter(pk__in=ids, status=CrewPlanStatus.DRAFT).select_related('role'))
        if receipts[key]['revision'] != revision:
            raise ValidationError('Данные на эту дату уже переносились из предыдущей версии. Сверьте изменения в рабочем черновике.')
        if len(plans) != len(ids):
            raise ValidationError('Данные уже переносились. Проверьте опубликованную расстановку на эту дату.')
        return plans, 0
    rows = _crew_rows(draft, work_date)
    plans = {}
    transferred = 0
    for role, employee, row in rows:
        if role.pk not in plans:
            plans[role.pk] = CrewPlan.objects.select_for_update().filter(
                role=role, work_date=work_date, status=CrewPlanStatus.DRAFT,
            ).first()
            if not plans[role.pk]:
                plans[role.pk], _ = get_or_create_crew_draft(role=role, work_date=work_date, actor=actor)
        _check_crew_date(role, employee, work_date)
        plan = plans[role.pk]
        if _check_transfer_slot(plan, employee, row):
            plans[role.pk] = update_crew_draft_slot(
                plan=plan, equipment=row['equipment'], employee=employee, shift_type=row['work_shift'],
                expected_version=plan.version, actor=actor,
            )
            transferred += 1
    # Keep a receipt across project revisions: a repeat must not refill a slot
    # that the deputy deliberately cleared after the initial transfer.
    draft.decisions[TRANSFER_RECEIPTS] = {**receipts, key: {'revision': revision, 'plans': [p.pk for p in plans.values()]}}
    draft.save(update_fields=['decisions'])
    return list(plans.values()), transferred


def project_checkin_url(draft, row):
    token = signing.dumps([draft.pk, draft.revision, int(row['employee_id'])], salt=CHECKIN_SALT)
    return reverse('settlement_map') + '?' + urlencode({'bed': row['bed'], 'arrival_project': token})


def project_checkin_reference(token, *, lock=False):
    if not isinstance(token, str):
        raise ValidationError('Ссылка на проект заезда недействительна.')
    try:
        project_id, revision, employee_id = signing.loads(token, salt=CHECKIN_SALT)
    except signing.BadSignature as error:
        raise ValidationError('Ссылка на проект заезда недействительна.') from error
    return _approved_revision(project_id, revision, lock=lock), employee_id


def project_checkin_context(token, *, reference=None):
    draft, employee_id = reference or project_checkin_reference(token)
    today = business_localtime(timezone.now()).date()
    if draft.target.ends_on <= today:
        raise ValidationError('Период для заселения по этому проекту завершён.')
    row = next((row for row in housing_suggestions(draft) if int(row['employee_id']) == employee_id), None)
    if not row or not row['map_url']:
        raise ValidationError('В актуальном проекте нет койки для этого сотрудника.')
    if row['housing_issue']:
        raise ValidationError(row['housing_issue'])
    employee = Employee.objects.get(pk=employee_id)
    return {
        'token': token, 'bed': row['bed'], 'name': employee.full_name,
        'subject': f'employee:{employee_id}', 'personnel_number': employee.personnel_number,
        'arrival': row['arrival'], 'departure': row['departure'],
        'min_arrival': (draft.target.starts_on - timedelta(days=bool(row.get('early_night')))).isoformat(),
        'max_departure': draft.target.ends_on.isoformat(),
        'today': today.isoformat(),
    }


def validate_project_checkin(context, payload):
    if payload.get('subject') != context['subject'] or payload.get('bed_stable_id') != context['bed']:
        raise ValidationError('Жилец или койка отличаются от утверждённого проекта.')
    for field in ('arrival', 'departure'):
        if context[field] and payload.get(field) != context[field]:
            raise ValidationError('Даты отличаются от утверждённого списка заезда.')
        if not payload.get(field):
            raise ValidationError('Укажите недостающие даты проживания.')
    arrival, departure = payload['arrival'], payload['departure']
    if not context['min_arrival'] <= arrival < departure <= context['max_departure']:
        raise ValidationError('Даты проживания должны идти по порядку и укладываться в целевую вахту.')
    bed = PhysicalBed.objects.get(stable_id=context['bed'])
    if bed.pk in planned_blocked_bed_ids(bed_ids=[bed.pk]):
        raise ValidationError('Койка уже в резерве или подготовлена для другого приезда.')

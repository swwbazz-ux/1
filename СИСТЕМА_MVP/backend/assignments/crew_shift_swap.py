from django.core.exceptions import ValidationError
from django.db import transaction

from users.models import AdminActionLog, Role

from .crew_categories import CATEGORY_LABELS
from .housing_crew import get_housing_workspace, housing_crew_member_ids
from .models import CrewPlan, CrewPlanSlot, CrewPlanStatus, WorkShiftType
from .services import get_or_create_crew_draft, production_work_date


OCCUPANT_FIELDS = ('employee_id', 'secondary_employee_id', 'reported_employee_id')


def _stale():
    return ValidationError('Одна из вкладок уже изменилась. Обновите расстановку и повторите обмен.', code='stale_version')


@transaction.atomic
def swap_crew_shifts(*, plan, expected_version, access, preview, versions):
    from settlement.watch_arrival_transfer import transferred_project

    roles = list(Role.objects.filter(code__in=CATEGORY_LABELS, is_active=True).order_by('pk'))
    drafts = CrewPlan.objects.filter(role_id__in=[role.pk for role in roles])
    housing = None
    if plan.housing_preparation_id:
        housing = get_housing_workspace(access, str(plan.housing_preparation_id), lock=not preview)
        drafts = drafts.filter(housing_preparation=housing, status=CrewPlanStatus.PREPARATION)
    else:
        if plan.work_date < production_work_date():
            raise ValidationError('Производственные сутки этого черновика уже завершены.', code='plan_work_date_closed')
        drafts = drafts.filter(work_date=plan.work_date, status=CrewPlanStatus.DRAFT)

    drafts = drafts.order_by('role_id')
    if not preview:
        drafts = drafts.select_for_update()
    plans = {draft.role_id: draft for draft in drafts}
    selected = plans.get(plan.role_id)
    if selected is None or selected.pk != plan.pk or selected.version != expected_version:
        raise _stale()
    if housing and any(draft.preparation_transferred_at for draft in plans.values()):
        raise ValidationError('Часть плана вахты уже перенесена. Обмен сменами доступен в действующей расстановке.')
    if not housing and any(transferred_project(draft) for draft in plans.values()):
        raise ValidationError('К этим суткам привязан проект заезда бригады. Общий обмен сменами недоступен.')

    current_versions = {str(draft.pk): draft.version for draft in plans.values()}
    if preview:
        return {
            'versions': current_versions,
            'scope': (
                f'План вахты · {housing.incoming_deputy.full_name} · заезд с {housing.arrival_from:%d.%m.%Y}'
                if housing else f'Рабочий черновик · {plan.work_date:%d.%m.%Y}'
            ),
        }
    if versions != current_versions:
        raise _stale()

    if not housing and plan.work_date == production_work_date():
        # An unopened category can still have an inherited crew for today.
        for role in roles:
            if role.pk not in plans:
                draft, created = get_or_create_crew_draft(role=role, work_date=plan.work_date, actor=access.employee)
                if not created:
                    raise _stale()
                plans[role.pk] = draft

    slots = CrewPlanSlot.objects.filter(plan_id__in=[draft.pk for draft in plans.values()])
    pairs = {}
    for slot in slots:
        pairs.setdefault((slot.plan_id, slot.equipment_id), {})[slot.shift_type] = slot

    updates = []
    employee_ids = set()
    for (plan_id, equipment_id), pair in pairs.items():
        first = pair.get(WorkShiftType.SHIFT_1)
        second = pair.get(WorkShiftType.SHIFT_2)
        day = tuple(getattr(first, field, None) for field in OCCUPANT_FIELDS)
        night = tuple(getattr(second, field, None) for field in OCCUPANT_FIELDS)
        if day == night:
            continue
        employee_ids.update(value for value in (*day, *night) if value is not None)
        if first is None:
            first = slots.create(plan_id=plan_id, equipment_id=equipment_id, shift_type=WorkShiftType.SHIFT_1)
        if second is None:
            second = slots.create(plan_id=plan_id, equipment_id=equipment_id, shift_type=WorkShiftType.SHIFT_2)
        for slot, crew in ((first, night), (second, day)):
            for field, value in zip(OCCUPANT_FIELDS, crew):
                setattr(slot, field, value)
            updates.append(slot)

    if not updates:
        raise ValidationError('В выбранной расстановке пока нет экипажей для обмена.')
    if housing and employee_ids - housing_crew_member_ids(housing):
        raise ValidationError('В плане есть сотрудники вне связанной карты расселения.')

    # Keep baseline occupants on their original shifts. Clear unique assignments
    # before writing the swapped occupants so the same IDs can change rows.
    slots.filter(pk__in=[slot.pk for slot in updates]).update(**dict.fromkeys(OCCUPANT_FIELDS))
    CrewPlanSlot.objects.bulk_update(updates, OCCUPANT_FIELDS)
    changed_plan_ids = {slot.plan_id for slot in updates}
    for draft in plans.values():
        if draft.pk in changed_plan_ids:
            draft.version += 1
            draft.updated_by = access.employee
            draft.save(update_fields=['version', 'updated_by', 'updated_at'])

    AdminActionLog.objects.create(
        actor=access.employee,
        action='Обмен первой и второй смен по всей технике',
        action_code='deputy_crew_shifts_swapped',
        object_type='HousingPreparation' if housing else 'CrewPlan',
        object_id=str(housing.pk if housing else plan.pk),
        object_repr=f'{plan.work_date:%d.%m.%Y}',
        new_value=f'Изменено категорий техники: {len(changed_plan_ids)}',
    )
    return selected

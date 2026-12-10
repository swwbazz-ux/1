from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from assignments.models import (
    AssignmentStatus,
    EquipmentAssignment,
    ExcavatorPlacement,
    HaulAssignment,
)
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, EquipmentModel, EquipmentState, EquipmentType, LoadingPoint, RockType, TruckCapacityRule
from shifts.models import EmployeeShift
from trips.models import Trip
from users.models import Employee, EmployeeAccess, Role

from .models import bump_operational_state


PRODUCTION_STATE_MODELS = (
    Employee,
    EmployeeAccess,
    Role,
    Equipment,
    EquipmentType,
    EquipmentModel,
    EquipmentState,
    RockType,
    DumpPoint,
    LoadingPoint,
    TruckCapacityRule,
    HaulAssignment,
    ExcavatorPlacement,
    EmployeeShift,
    Trip,
    DowntimeReason,
    DowntimeEvent,
)

EVENT_TYPE_BY_MODEL = {
    Employee: 'employee_changed',
    EmployeeAccess: 'access_changed',
    Role: 'access_changed',
    Equipment: 'equipment_changed',
    EquipmentType: 'reference_changed',
    EquipmentModel: 'reference_changed',
    EquipmentState: 'reference_changed',
    RockType: 'reference_changed',
    DumpPoint: 'reference_changed',
    LoadingPoint: 'reference_changed',
    TruckCapacityRule: 'reference_changed',
    HaulAssignment: 'assignment_changed',
    ExcavatorPlacement: 'assignment_changed',
    EmployeeShift: 'shift_changed',
    Trip: 'trip_changed',
    DowntimeReason: 'reference_changed',
    DowntimeEvent: 'downtime_changed',
}


def active_employee_equipment_ids(employee_id):
    equipment_ids = set(
        EmployeeShift.objects.filter(
            employee_id=employee_id,
            closed_at__isnull=True,
            equipment_id__isnull=False,
        ).values_list('equipment_id', flat=True)
    )
    equipment_ids.update(
        EquipmentAssignment.objects.within_watch().filter(
            employee_id=employee_id,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
        ).values_list('equipment_id', flat=True)
    )
    return sorted(equipment_ids)


def build_event_payload(sender, instance, action):
    payload = {'action': action}
    if sender is Employee:
        payload['employee_id'] = instance.pk
        payload['equipment_ids'] = active_employee_equipment_ids(instance.pk)
    elif sender is EmployeeAccess:
        payload.update({
            'employee_id': instance.employee_id,
            'equipment_ids': active_employee_equipment_ids(instance.employee_id),
            'access_id': instance.pk,
            'role_id': instance.role_id,
            'role_code': getattr(getattr(instance, 'role', None), 'code', ''),
        })
    elif sender is Role:
        payload.update({
            'role_id': instance.pk,
            'role_code': getattr(instance, 'code', ''),
        })
    elif sender is DowntimeEvent:
        reason = getattr(instance, 'reason', None)
        payload.update({
            'downtime_id': instance.pk,
            'equipment_id': instance.equipment_id,
            'employee_id': instance.employee_id,
            'reason_id': instance.reason_id,
            'reason': str(reason) if reason else '',
            'started_at': instance.started_at.isoformat() if instance.started_at else '',
            'ended_at': instance.ended_at.isoformat() if instance.ended_at else '',
            'active': not bool(instance.ended_at),
            'equipment_state_code': downtime_equipment_state_code(reason),
        })
    elif sender is Equipment:
        payload.update({
            'equipment_id': instance.pk,
            'equipment_type_id': instance.equipment_type_id,
        })
    elif sender is HaulAssignment:
        payload.update({
            'assignment_id': instance.pk,
            'truck_id': instance.truck_id,
            'excavator_id': instance.excavator_id,
        })
    elif sender is ExcavatorPlacement:
        payload.update({
            'placement_id': instance.pk,
            'excavator_id': instance.excavator_id,
        })
    elif sender is EmployeeShift:
        payload.update({
            'shift_id': instance.pk,
            'employee_id': instance.employee_id,
            'equipment_id': instance.equipment_id,
            'workplace_code': instance.workplace_code,
        })
    elif sender is Trip:
        payload.update({
            'trip_id': instance.pk,
            'truck_id': instance.truck_id,
            'excavator_id': instance.excavator_id,
            'loading_shift_id': instance.loading_shift_id,
            'unloading_shift_id': instance.unloading_shift_id,
            'status': instance.status,
        })
    return payload


def bump_for_instance(sender, instance, action):
    event_type = EVENT_TYPE_BY_MODEL.get(sender, 'state_changed')
    bump_operational_state(
        f'{sender.__name__}:{action}',
        event_type=event_type,
        object_type=sender.__name__,
        object_id=getattr(instance, 'pk', '') or '',
        payload=build_event_payload(sender, instance, action),
    )
    if sender in {ExcavatorPlacement, RockType, DumpPoint, LoadingPoint} or (
        sender is Equipment and is_excavator(instance)
    ):
        # A role-only event is understood by the already running SSE workers.
        # The driver fetches the catalogue with their own session.
        bump_operational_state(
            'DriverExcavatorCatalog:changed',
            event_type='driver_catalog_changed',
            object_type='DriverExcavatorCatalog',
            payload={'role_code': 'driver'},
        )


def downtime_equipment_state_code(reason):
    if not reason:
        return 'downtime'
    return reason.effective_equipment_state_code


def production_event_action(sender, instance, created=False):
    if sender is DowntimeEvent:
        if instance.ended_at:
            return 'downtime_closed'
        return 'downtime_started' if created else 'downtime_updated'
    return 'save'


def is_excavator(equipment):
    equipment_type_name = getattr(getattr(equipment, 'equipment_type', None), 'name', '')
    return 'экскаватор' in equipment_type_name.lower()


@receiver(pre_save, sender=Equipment)
def remember_equipment_previous_active_state(sender, instance, **kwargs):
    if not instance.pk:
        instance._previous_is_active = None
        return
    instance._previous_is_active = (
        sender.objects
        .filter(pk=instance.pk)
        .values_list('is_active', flat=True)
        .first()
    )


def release_disabled_excavator_complex(excavator):
    previous_is_active = getattr(excavator, '_previous_is_active', None)
    if previous_is_active is not True or excavator.is_active or not is_excavator(excavator):
        return

    changed_at = timezone.now()
    # The rich release event below is the single assignment event for this
    # compound mutation. A normal save() here would also trigger a generic
    # ExcavatorPlacement event before all affected assignments were released.
    placement_changed = bool(
        ExcavatorPlacement.objects
        .filter(excavator=excavator)
        .exclude(zone=ExcavatorPlacement.Zone.INACTIVE)
        .update(
            zone=ExcavatorPlacement.Zone.INACTIVE,
            changed_at=changed_at,
        )
    )

    assignments_to_end = (
        HaulAssignment.objects
        .filter(excavator=excavator, ended_at__isnull=True)
        .exclude(status=AssignmentStatus.CANCELLED)
    )
    released_truck_ids = list(assignments_to_end.values_list('truck_id', flat=True))
    ended_assignments = assignments_to_end.update(ended_at=changed_at)

    if placement_changed or ended_assignments:
        bump_operational_state(
            'Equipment:disable_release_complex',
            event_type='assignment_changed',
            object_type='Equipment',
            object_id=excavator.pk,
            payload={
                'action': 'release_disabled_excavator',
                'excavator_id': excavator.pk,
                'truck_ids': released_truck_ids,
                'ended_assignments': ended_assignments,
                'placement_changed': placement_changed,
            },
        )


@receiver(post_save)
def bump_production_state_on_save(sender, instance, created=False, **kwargs):
    if sender not in PRODUCTION_STATE_MODELS:
        return
    bump_for_instance(sender, instance, production_event_action(sender, instance, created))
    if sender is Equipment:
        release_disabled_excavator_complex(instance)


@receiver(post_delete)
def bump_production_state_on_delete(sender, instance, **kwargs):
    if sender not in PRODUCTION_STATE_MODELS:
        return
    bump_for_instance(sender, instance, 'delete')

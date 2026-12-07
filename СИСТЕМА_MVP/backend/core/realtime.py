import json

from assignments.models import AssignmentStatus, EquipmentAssignment, HaulAssignment
from shifts.models import EmployeeShift


PRODUCTION_EVENT_TYPES = {
    'equipment_changed',
    'assignment_changed',
    'personnel_assignment_changed',
    'shift_changed',
    'reference_changed',
    'downtime_changed',
    'trip_changed',
    'driver_shift_opened',
    'driver_shift_closed',
    'shift_readings_corrected',
    'excavator_shift_opened',
    'excavator_shift_closed',
    'excavator_shift_readings_corrected',
    'test_shift_data_reset',
}
ACCESS_EVENT_TYPES = {
    'active_role_changed',
    'access_changed',
    'employee_changed',
}
GLOBAL_PRODUCTION_ROLES = {'dispatcher', 'mining_master'}
MANAGEMENT_EVENT_TYPES = PRODUCTION_EVENT_TYPES | {'personnel_changed'}
ADMIN_EVENT_TYPES = {
    'equipment_changed',
    'assignment_changed',
    'personnel_assignment_changed',
    'reference_changed',
    'employee_changed',
    'access_changed',
    'personnel_changed',
    'work_assignment_changed',
    'test_shift_data_reset',
}
MAX_EVENT_SCAN = 1000


def _as_int_set(value):
    if value is None or value == '':
        return set()
    if not isinstance(value, (list, tuple, set)):
        value = [value]
    result = set()
    for item in value:
        try:
            result.add(int(item))
        except (TypeError, ValueError):
            continue
    return result


def _payload_ids(payload, singular, plural):
    return _as_int_set(payload.get(singular)) | _as_int_set(payload.get(plural))


def _event_equipment_ids(payload):
    return (
        _payload_ids(payload, 'equipment_id', 'equipment_ids')
        | _payload_ids(payload, 'truck_id', 'truck_ids')
        | _payload_ids(payload, 'excavator_id', 'excavator_ids')
    )


def _event_employee_ids(payload):
    return _payload_ids(payload, 'employee_id', 'employee_ids')


def _event_access_ids(payload):
    return (
        _payload_ids(payload, 'access_id', 'access_ids')
        | _payload_ids(payload, 'active_access_id', 'active_access_ids')
    )


def _event_role_codes(payload):
    values = []
    for key in ('role_code', 'active_role_code'):
        value = str(payload.get(key) or '').strip()
        if value:
            values.append(value)
    role_codes = payload.get('role_codes')
    if isinstance(role_codes, (list, tuple, set)):
        values.extend(str(value).strip() for value in role_codes if str(value).strip())
    return set(values)


def selected_equipment_ids_for_access(access):
    """Return equipment selected directly for this employee/role.

    Unlike the effective realtime set, this intentionally excludes equipment
    linked only through a ``HaulAssignment``. Those links are operational
    events, not a change of the authenticated cursor identity.
    """
    role_code = access.role.code
    equipment_ids = set(
        EmployeeShift.objects.filter(
            employee_id=access.employee_id,
            closed_at__isnull=True,
            equipment_id__isnull=False,
            workplace_code=role_code,
        ).values_list('equipment_id', flat=True)
    )
    equipment_ids.update(
        EquipmentAssignment.objects.within_watch().filter(
            employee_id=access.employee_id,
            role_id=access.role_id,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
        ).values_list('equipment_id', flat=True)
    )
    return equipment_ids


def _worker_equipment_ids(access, *, own_equipment_ids=None):
    equipment_ids = (
        selected_equipment_ids_for_access(access)
        if own_equipment_ids is None else set(own_equipment_ids)
    )
    role_code = access.role.code
    if role_code == 'driver':
        equipment_ids.update(
            HaulAssignment.objects.filter(
                truck_id__in=equipment_ids,
                ended_at__isnull=True,
            )
            .exclude(status=AssignmentStatus.CANCELLED)
            .values_list('excavator_id', flat=True)
        )
    elif role_code == 'excavator_operator':
        equipment_ids.update(
            HaulAssignment.objects.filter(
                excavator_id__in=equipment_ids,
                ended_at__isnull=True,
            )
            .exclude(status=AssignmentStatus.CANCELLED)
            .values_list('truck_id', flat=True)
        )
    return equipment_ids


def worker_equipment_ids_for_access(access):
    """Return the same scoped equipment set used by realtime relevance checks."""
    return _worker_equipment_ids(access)


def _personal_access_event(event_type, payload, access):
    employee_ids = _event_employee_ids(payload)
    access_ids = _event_access_ids(payload)
    role_codes = _event_role_codes(payload)
    if access.employee_id in employee_ids or access.id in access_ids:
        if (
            event_type == 'personnel_assignment_changed'
            and role_codes
            and access.role.code not in role_codes
        ):
            return False
        return True
    if (
        event_type == 'access_changed'
        and not employee_ids
        and not access_ids
        and role_codes
        and access.role.code in role_codes
    ):
        return True
    return False


def event_is_relevant(
    event, access, *, equipment_ids=None, driver_shift_ids=None, own_equipment_ids=None,
):
    payload = event.payload if isinstance(event.payload, dict) else {}
    event_type = event.event_type
    role_code = access.role.code

    if (role_code == 'driver' and event_type == 'assignment_changed'
            and event.object_type == 'HaulAssignment'):
        truck_ids = _payload_ids(payload, 'truck_id', 'truck_ids')
        if truck_ids:
            # Общий экскаватор не делает водителя адресатом чужого назначения.
            if own_equipment_ids is None:
                own_equipment_ids = selected_equipment_ids_for_access(access)
            return bool(truck_ids & own_equipment_ids)

    if (role_code == 'driver' and event_type == 'trip_changed'
            and payload.get('action') == 'truck_loaded'
            and payload.get('driver_participation_recorded')):
        if driver_shift_ids is None:
            driver_shift_ids = set(EmployeeShift.objects.filter(
                employee_id=access.employee_id, closed_at__isnull=True,
            ).values_list('pk', flat=True))
        return payload.get('driver_control_shift_id') in driver_shift_ids

    if _personal_access_event(event_type, payload, access):
        return True
    if event_type == 'active_role_changed':
        return False
    if role_code in GLOBAL_PRODUCTION_ROLES:
        return event_type in PRODUCTION_EVENT_TYPES | ACCESS_EVENT_TYPES
    if role_code == 'manager':
        return event_type in MANAGEMENT_EVENT_TYPES
    if role_code == 'admin':
        return event_type in ADMIN_EVENT_TYPES
    if role_code not in {'driver', 'excavator_operator'}:
        return False
    if event_type == 'reference_changed':
        return True

    event_role_codes = _event_role_codes(payload)
    event_employee_ids = _event_employee_ids(payload)
    event_access_ids = _event_access_ids(payload)
    event_equipment_ids = _event_equipment_ids(payload)
    has_declared_entity_scope = any(
        key in payload
        for key in (
            'employee_id',
            'employee_ids',
            'access_id',
            'access_ids',
            'active_access_id',
            'active_access_ids',
            'equipment_id',
            'equipment_ids',
            'truck_id',
            'truck_ids',
            'excavator_id',
            'excavator_ids',
        )
    )
    if (
        event_type == 'personnel_assignment_changed'
        and event_role_codes
        and role_code not in event_role_codes
    ):
        return False
    if (
        event_type == 'personnel_assignment_changed'
        and payload.get('action') == 'crew_plan_published'
        and any(key in payload for key in ('employee_id', 'employee_ids'))
    ):
        return access.employee_id in event_employee_ids
    if access.employee_id in event_employee_ids:
        return True
    equipment_ids = equipment_ids if equipment_ids is not None else _worker_equipment_ids(access)
    if equipment_ids & event_equipment_ids:
        return True
    has_narrow_scope = bool(event_employee_ids or event_access_ids or event_equipment_ids)
    if (
        not has_narrow_scope
        and not has_declared_entity_scope
        and event_role_codes
        and role_code in event_role_codes
    ):
        return True
    has_explicit_scope = bool(
        event_equipment_ids
        or event_employee_ids
        or event_access_ids
        or event_role_codes
        or has_declared_entity_scope
    )
    # Events written before scoped payloads were introduced are conservative:
    # one related screen refresh is safer than silently advancing past state.
    return event_type in PRODUCTION_EVENT_TYPES and not has_explicit_scope


def collapse_duplicate_business_events(events):
    enriched_keys = {
        (event.event_type, event.object_type, event.object_id)
        for event in events
        if isinstance(event.payload, dict)
        and event.payload.get('action') not in {None, '', 'save'}
    }
    collapsed = []
    signatures = set()
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        key = (event.event_type, event.object_type, event.object_id)
        if payload.get('action') == 'save' and key in enriched_keys:
            continue
        signature = (
            key,
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str),
        )
        if signature in signatures:
            continue
        signatures.add(signature)
        collapsed.append(event)
    return collapsed


def serialize_event(event):
    return {
        'version': event.version,
        'type': event.event_type,
        'object_type': event.object_type,
        'object_id': event.object_id,
        'reason': event.reason,
        'payload': event.payload,
        'created_at': event.created_at.isoformat(),
    }


def driver_excavator_catalog_changed(event):
    payload = event.payload if isinstance(event.payload, dict) else {}
    return (
        (event.event_type == 'assignment_changed' and event.object_type == 'ExcavatorPlacement')
        or (event.event_type == 'equipment_changed' and event.object_type == 'Equipment'
            and bool(payload.get('excavator_id')))
        or (event.event_type == 'assignment_changed' and payload.get('action') == 'release_disabled_excavator')
        or (event.event_type == 'reference_changed' and event.object_type in {'RockType', 'DumpPoint', 'LoadingPoint'})
    )


def serialize_addressed_event(event, access, *, deputy_dispatcher_viewer=False, **scope):
    catalog_changed = access.role.code == 'driver' and driver_excavator_catalog_changed(event)
    if deputy_dispatcher_viewer and event.event_type in PRODUCTION_EVENT_TYPES:
        return {'version': event.version, 'type': event.event_type}
    if event_is_relevant(event, access, **scope):
        if deputy_dispatcher_viewer:
            return {'version': event.version, 'type': event.event_type}
        serialized = serialize_event(event)
        if catalog_changed:
            serialized['driver_catalog_changed'] = True
        return serialized
    if catalog_changed:
        # A driver can read the catalogue for any active excavator.
        # The original event, including its actor and assignments, stays scoped.
        return {'version': event.version, 'type': 'driver_catalog_changed', 'payload': {}}
    return None


def relevant_event_page(events_queryset, access, *, limit, deputy_dispatcher_viewer=False):
    scanned_events = list(events_queryset[:MAX_EVENT_SCAN + 1])
    scan_truncated = len(scanned_events) > MAX_EVENT_SCAN
    scan_window = scanned_events[:MAX_EVENT_SCAN]
    events = collapse_duplicate_business_events(scan_window)
    equipment_ids = None
    own_equipment_ids = None
    if access.role.code in {'driver', 'excavator_operator'}:
        own_equipment_ids = selected_equipment_ids_for_access(access)
        equipment_ids = _worker_equipment_ids(access, own_equipment_ids=own_equipment_ids)
    driver_shift_ids = None
    if access.role.code == 'driver' and any(
        isinstance(event.payload, dict) and event.payload.get('driver_participation_recorded')
        for event in events
    ):
        driver_shift_ids = set(EmployeeShift.objects.filter(
            employee_id=access.employee_id, closed_at__isnull=True,
        ).values_list('pk', flat=True))
    relevant = []
    for event in events:
        addressed = serialize_addressed_event(
            event, access, equipment_ids=equipment_ids, driver_shift_ids=driver_shift_ids,
            own_equipment_ids=own_equipment_ids, deputy_dispatcher_viewer=deputy_dispatcher_viewer,
        )
        if addressed is not None:
            relevant.append(addressed)
    returned_events = relevant[:limit]
    relevant_truncated = len(relevant) > limit
    if relevant_truncated:
        first_unsent_version = relevant[limit]['version']
        scanned_through_version = max(
            (
                event.version
                for event in scan_window
                if event.version < first_unsent_version
            ),
            default=None,
        )
    else:
        scanned_through_version = scan_window[-1].version if scan_window else None
    return (
        returned_events,
        scan_truncated or relevant_truncated,
        scanned_through_version,
    )


def relevant_event_delta(events_queryset, access, *, limit):
    """Backward-compatible two-value wrapper for existing callers/tests."""
    events, truncated, _scanned_through_version = relevant_event_page(
        events_queryset,
        access,
        limit=limit,
    )
    return events, truncated

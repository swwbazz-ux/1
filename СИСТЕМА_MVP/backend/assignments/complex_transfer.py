"""Доступный возврат состава в квитанции серверной команды переноса."""

from shifts.models import ShiftClientAction

from .models import HaulAssignmentAction

TRANSFER_ACTION = 'dispatcher_complex_transfer'
RESTORE_ACTION = 'dispatcher_complex_restore'
TRANSFER_STATE_KEY = 'complex_transfer'


def open_complex_transfers(source_ids):
    return ShiftClientAction.objects.filter(
        action_type=TRANSFER_ACTION,
        response_payload__complex_transfer__available=True,
        response_payload__complex_transfer__source_id__in=source_ids,
    )


def deactivate_complex_transfer(receipt):
    state = receipt.response_payload[TRANSFER_STATE_KEY]
    state['available'] = False
    receipt.save(update_fields=['response_payload'])


def invalidate_complex_transfer(source_id):
    for receipt in open_complex_transfers([source_id]):
        deactivate_complex_transfer(receipt)


def remaining_transfer_assignments(receipt, projected):
    state = receipt.response_payload[TRANSFER_STATE_KEY]
    # The assignment id identifies the particular decision, not just its destination.
    assignment_ids = set(state['assignment_ids'])
    return [
        assignment for assignment in projected.values()
        if assignment.id in assignment_ids and assignment.excavator_id == state['target_id']
        and assignment.action == HaulAssignmentAction.ASSIGN
    ]

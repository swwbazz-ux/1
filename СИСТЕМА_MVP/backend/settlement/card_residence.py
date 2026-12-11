from django.utils import timezone

from .models import EmployeeBedOccupancy
from .services import effective_occupancy_at_q


def resident_current_occupancy(moment, **subject):
    return (
        EmployeeBedOccupancy.objects
        .filter(effective_occupancy_at_q(moment), **subject)
        .select_related('physical_bed__room__dormitory')
        .order_by('pk')
        .first()
    )


def occupancy_residence_label(occupancy):
    if occupancy is None:
        return 'Фактическое место проживания не назначено.'
    bed = occupancy.physical_bed
    room = bed.room
    return (
        f'КИС-{room.dormitory.number}, этаж {room.floor}, '
        f'комната {room.number}, блок {bed.get_block_display()}, '
        f'койка {bed.position} ({bed.stable_id})'
    )


def employee_current_residence_label(employee):
    return occupancy_residence_label(resident_current_occupancy(timezone.now(), resident__employee=employee))

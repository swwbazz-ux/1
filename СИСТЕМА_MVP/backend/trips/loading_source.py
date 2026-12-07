"""Rules shared by the driver catalog and its saved work context."""


def missing_loading_fields(*, horizon, block, rock_name, loading_point=''):
    """A named loading point has no face coordinates."""
    if loading_point and loading_point.strip():
        return []
    missing = []
    if not horizon:
        missing.append('loading_horizon')
    if not block and (rock_name or '').strip().casefold() != 'рыхлая порода':
        missing.append('loading_block')
    return missing


def loading_point_choices(*current_ids):
    from django.db.models import Q
    from references.models import LoadingPoint

    return LoadingPoint.objects.filter(Q(is_active=True) | Q(pk__in=current_ids)).order_by('name', 'pk')


def resolve_loading_point(payload, placement=None):
    """Legacy settings updates keep the selected point. New updates name its catalog ID."""
    mode = payload.get('loading_source')
    if mode is None:
        return placement.loading_point_ref if placement else None
    if mode == 'face':
        return None
    point_id = str(payload.get('loading_point_id') or '')
    if mode == 'point' and point_id.isascii() and point_id.isdecimal() and len(point_id) <= 19:
        pk = int(point_id)
        if 0 < pk < 2**63:
            selected = loading_point_choices(placement.loading_point_ref_id if placement else None).filter(pk=pk).first()
            if selected:
                return selected
    raise ValueError('Выберите действующую точку отгрузки из справочника.')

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


def resolve_loading_point(payload, previous=''):
    """Omitted mode is a legacy client. Only an explicit switch can clear a point."""
    mode = payload.get('loading_source')
    if mode is None:
        return previous or ''
    if mode == 'face':
        return ''
    if mode != 'point':
        raise ValueError('Выберите место погрузки.')
    value = payload.get('loading_point')
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 64:
        raise ValueError('Укажите название точки погрузки (до 64 символов).')
    return value.strip()

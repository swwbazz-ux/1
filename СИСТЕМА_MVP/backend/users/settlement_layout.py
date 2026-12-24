"""Последний замер карты для каждой авторизованной сессии, без данных жильцов."""
import json
import logging
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.cache import caches
from django.core.cache.backends.filebased import FileBasedCache
from django.core.cache.backends.locmem import LocMemCache
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .role_apps import get_role_app_for_request


logger = logging.getLogger(__name__)
LAYOUT_TTL = timedelta(hours=24)
MAP_PATHS = ('/clerk/', '/clerk/settlement/')
DIMENSIONS = ('screen_w', 'screen_h', 'window_w', 'window_h', 'map_w', 'map_h', 'bar_h')
FLAGS = ('scroll_x', 'scroll_y', 'clipped', 'wrapped', 'compact')
FIELDS = frozenset((*DIMENSIONS, *FLAGS, 'scale', 'view'))


def _store():
    backend = caches['default']
    if isinstance(backend, LocMemCache):
        # В памяти одного воркера замер недоступен другим воркерам и manage.py.
        return FileBasedCache(
            Path(settings.PORTAL_PRIVATE_MEDIA_ROOT) / 'settlement-layout-cache',
            {'OPTIONS': {'MAX_ENTRIES': 256}},
        )
    return backend


def _key(access_id, session_key):
    digest = salted_hmac('clerk-layout-v1', f'{access_id}:{session_key}', algorithm='sha256')
    return 'clerk-layout-v1:' + digest.hexdigest()


def _valid(data):
    return (
        isinstance(data, dict) and data.keys() == FIELDS
        and data['view'] in ('current', 'next', 'saved')
        and all(type(data[k]) is int and 1 <= data[k] <= 65535 for k in DIMENSIONS)
        and type(data['scale']) is int and 10 <= data['scale'] <= 3200
        and all(type(data[k]) is bool for k in FLAGS)
    )


def record_map_layout(request):
    """Вызывается только после успешной проверки сессии в foreground heartbeat."""
    raw = request.POST.get('settlement_layout')
    if not raw or len(raw) > 512 or request.POST.get('path') not in MAP_PATHS:
        return
    try:
        app = get_role_app_for_request(request)
        if app and app.role_code != 'settlement_clerk':
            return
        data = json.loads(raw)
        if not _valid(data):
            return
        key = _key(request.session['employee_access_id'], request.session.session_key)
        _store().set(key, dict(data, received_at=timezone.now()), int(LAYOUT_TTL.total_seconds()))
    except (ValueError, RecursionError):
        return
    except Exception:
        # Отказ хранилища не должен прерывать сигнал присутствия.
        logger.warning('Не удалось сохранить размеры карты расселения')


def layouts_by_session(sessions):
    """Возвращает только замеры доступных сессий рабочего места делопроизводителя."""
    keys = {
        _key(s.access_id, s.session_key): s.pk
        for s in sessions if s.app_code == 'settlement_clerk' and s.role_code in ('admin', 'settlement_clerk')
    }
    if not keys:
        return {}
    cached = _store().get_many(keys)
    return {keys[key]: data for key, data in cached.items() if key in keys}

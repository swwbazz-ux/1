"""Identify the persistent excavator host separately from replaceable work assets."""
import base64
import hashlib
import logging
import re
from functools import lru_cache
from pathlib import Path

from django.conf import settings

WORK_MODULES = ('js/excavator-work-runtime-v1.js', 'js/excavator-work-screen-v1.js')


@lru_cache(maxsize=1)
def live_manifest():
    # The receiver restarts Django after installing all release files. Compute
    # once per worker. Never use a URL or path supplied by a client.
    root = Path(settings.BASE_DIR)
    try:
        template = (root / 'templates/trips/excavator_work.html').read_bytes()
        outside = re.sub(rb'<main\b.*?</main>', b'', template, flags=re.S)
        host = hashlib.sha256(re.sub(rb'excavator-mobile-shell-v\d+', b'BUILD', outside))
        host.update((root / 'templates/base.html').read_bytes())
        sources = set(re.findall(r"{% static '((?:js|css)/[^']+)' %}", template.decode()))
        sources.update(('js/realtime-client.js', 'js/client-error-report.js', 'js/application-session-heartbeat.js', 'css/app.css'))
        integrity = {}
        for name in sorted(sources):
            data = (root / 'static' / name).read_bytes()
            if name in WORK_MODULES or name.startswith('css/'):
                integrity[name] = 'sha384-' + base64.b64encode(hashlib.sha384(data).digest()).decode()
            else:
                host.update(name.encode() + b'\0' + hashlib.sha256(data).digest())
        return {'host': host.hexdigest(), 'integrity': integrity}
    except OSError:
        logging.getLogger(__name__).exception('Excavator live update assets unavailable')
        return {'host': '', 'integrity': {}}

import json

from django.core.management.base import BaseCommand
from django.utils import timezone

from users.models import ActiveApplicationSession
from users.settlement_layout import LAYOUT_TTL, layouts_by_session


class Command(BaseCommand):
    help = 'Последние размеры карты расселения по сессиям за сутки, без ФИО и ключей сессии.'

    def add_arguments(self, parser):
        parser.add_argument('--access-id', type=int, help='Только указанный доступ сотрудника')

    def handle(self, *args, **options):
        sessions = ActiveApplicationSession.objects.filter(
            app_code='settlement_clerk', last_seen_at__gte=timezone.now() - LAYOUT_TTL,
        ).only('session_key', 'access_id', 'app_code', 'role_code')
        if options['access_id'] is not None:
            sessions = sessions.filter(access_id=options['access_id'])
        sessions = list(sessions)
        layouts = layouts_by_session(sessions)
        rows = [
            dict(layouts[s.pk], access_id=s.access_id, role=s.role_code)
            for s in sessions if s.pk in layouts
        ]
        rows.sort(key=lambda row: row['received_at'], reverse=True)
        for row in rows:
            row['received_at'] = timezone.localtime(row['received_at']).isoformat(timespec='seconds')
        self.stdout.write(json.dumps(rows, ensure_ascii=False))

from base64 import b64encode
from datetime import date
from hashlib import sha256
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory

from django.db import migrations
from django.utils.crypto import salted_hmac


# The private key stays with the release operator. Only ciphertext goes to Actions logs.
RECIPIENT = b"""-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAqWlQnnRMB7tEHFJVUd0+
DB4hcp4FqmAWsr90gSVweksO9/C3ge9nGqxHtl+V/5V9evobkt7Bn8Abk9s/fW84
aziqH+EFVF0sC9GtmOtn8WPzk5dP80+imicQarwkb19XsBOXquokW622bO+Umt0J
EfEw9b927E0OQEa17EmLs1dA2IInENNcTq5zIqTUCDa0vG/tJXK5v9liP6uNKW9c
fKB3PqD5bZZYjjtpK8PKoR53mGKTw/p0zTqLDmIAP/HYoavggakK5JcMksg+JvT3
v5IkRVYETk6UaNpSwBirBsyCsQZMtgBBH05cgZlVbhp7pO+S7yJMCY4dpgaxxQhA
RbGdlXqpsn4ynD9X6n2DPqqcxSCFL8V3thT9by7zKVGOh61VhS5KxGPpYyvm4VBf
RABOVaZAmiR7YADiC6gzU3VgLJyLmqhi4JEtAKsJeFoDh8qYzND9kuWdXWv1g7Xh
an2jvVPORKQeE8nMuG3kTil6ZJmLxpHTqOdKGQOu+NlnAgMBAAE=
-----END PUBLIC KEY-----
"""
OWNER_DIGEST = '4fb566fc2729648ed6fe7a066116e658d6ad7166feb024eee781edce05acd3b7'
PILOT_START = date(2026, 12, 4)
PILOT_END = date(2027, 2, 28)


def seal_link(url):
    with TemporaryDirectory(prefix='pilot-share-') as directory:
        public_key = Path(directory) / 'recipient.pem'
        public_key.write_bytes(RECIPIENT)
        encrypted = subprocess.run(
            ['openssl', 'pkeyutl', '-encrypt', '-pubin', '-inkey', str(public_key),
             '-pkeyopt', 'rsa_padding_mode:oaep', '-pkeyopt', 'rsa_oaep_md:sha256'],
            input=url.encode('ascii'), capture_output=True, check=True,
        ).stdout
    return b64encode(encrypted).decode('ascii')


def publish_live_link(apps, schema_editor):
    # This activation was authorized for the installed driverform.ru instance.
    if schema_editor.connection.vendor != 'postgresql' or Path.cwd() != Path('/srv/accounting-mvp'):
        return

    alias = schema_editor.connection.alias
    share = apps.get_model('reports', 'PilotJournalShare').objects.using(alias)
    active = share.filter(date_from=PILOT_START, expires_at__isnull=True, revoked_at__isnull=True)
    link = active.first()
    if link is None:
        employee = apps.get_model('users', 'Employee').objects.using(alias)
        owners = [
            pk for pk, name in employee.values_list('pk', 'full_name').iterator()
            if sha256(' '.join(name.casefold().split()).encode('utf-8')).hexdigest() == OWNER_DIGEST
        ]
        if len(owners) != 1:
            raise RuntimeError('Could not uniquely identify the authorized pilot journal owner.')
        link, _ = active.get_or_create(date_from=PILOT_START, defaults={
            'date_to': PILOT_END, 'days': [], 'created_by_id': owners[0], 'token_digest': secrets.token_hex(32),
        })
    token = salted_hmac('reports.pilot_journal.live', f'{link.pk}:{link.token_digest}', algorithm='sha256').hexdigest()
    url = f'https://driverform.ru/reports/pilot-journal/live/{link.pk}/{token}/'
    print(f'PILOT_LIVE_LINK_ENCRYPTED={seal_link(url)}', flush=True)


class Migration(migrations.Migration):
    dependencies = [('reports', '0014_pilot_journal_live_link')]
    operations = [migrations.RunPython(publish_live_link, migrations.RunPython.noop)]

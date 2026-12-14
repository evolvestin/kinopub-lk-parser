"""Persist DB-owned credentials for dependent containers on a private volume."""

import json
import os
import shlex
import tempfile
from pathlib import Path

from django.conf import settings


BOOTSTRAP_FILES = {
    'bot.env': ('BOT_TOKEN',),
    'telegram-bot-api.env': ('TELEGRAM_API_ID', 'TELEGRAM_API_HASH'),
}
BOOTSTRAP_KEYS = frozenset(key for keys in BOOTSTRAP_FILES.values() for key in keys)
RUNTIME_CONFIG_DIR = Path('/runtime-config')


def _atomic_write(path: Path, content: str) -> None:
    fd, temporary_path = tempfile.mkstemp(prefix=f'.{path.name}.', dir=RUNTIME_CONFIG_DIR)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            output.write(content)
        os.chmod(temporary_path, 0o640)
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def export_runtime_bootstrap_files(environment=None):
    """Atomically export service credentials and local override recovery data.

    The recovery copy preserves DEV overrides when a local database is replaced
    by a PROD backup. All files contain plaintext secrets and stay on a private
    Docker volume; values never go to command output or logs.
    """
    from app.models import RuntimeSetting

    environment = environment or settings.ENVIRONMENT
    rows = list(RuntimeSetting.objects.order_by('key'))
    settings_by_key = {
        row.key: row.value_for_environment(environment)
        for row in rows
        if row.key in BOOTSTRAP_KEYS and row.is_secret
    }
    RUNTIME_CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    for filename, keys in BOOTSTRAP_FILES.items():
        content = ''.join(
            f'{key}={shlex.quote(settings_by_key[key])}\n'
            for key in keys
            if settings_by_key.get(key)
        )
        _atomic_write(RUNTIME_CONFIG_DIR / filename, content)

    snapshot = {
        'version': 2,
        'environment': 'DEV',
        'settings': [
            {
                'key': row.key,
                'development_value': row.development_value,
                'value_type': row.value_type,
                'is_secret': row.is_secret,
                'description': row.description,
            }
            for row in rows
        ],
    }
    _atomic_write(
        RUNTIME_CONFIG_DIR / 'runtime-settings-DEV.json',
        json.dumps(snapshot, ensure_ascii=False, indent=2),
    )


def import_runtime_settings_snapshot(environment=None):
    """Restore local environment settings after its database is replaced."""
    from app.models import RuntimeSetting
    from app.runtime_config import RUNTIME_SETTING_TYPES, SECRET_RUNTIME_SETTINGS

    environment = environment or settings.ENVIRONMENT
    if environment != 'DEV':
        return 0
    snapshot_path = RUNTIME_CONFIG_DIR / 'runtime-settings-DEV.json'
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(snapshot, dict) or snapshot.get('environment') != 'DEV' or not isinstance(
        snapshot.get('settings'), list
    ):
        return 0

    restored = 0
    for item in snapshot['settings']:
        if not isinstance(item, dict):
            continue
        key = item.get('key')
        value_type = item.get('value_type')
        value = item.get('development_value')
        if value is None and item.get('environment') == 'DEV':
            # Read snapshots made before runtime settings were consolidated.
            value = item.get('value')
        is_secret = item.get('is_secret')
        description = item.get('description', '')
        if (
            key not in RUNTIME_SETTING_TYPES
            or value_type != RUNTIME_SETTING_TYPES[key]
            or not isinstance(value, str)
            or not isinstance(is_secret, bool)
            or is_secret != (key in SECRET_RUNTIME_SETTINGS)
            or not isinstance(description, str)
        ):
            continue
        RuntimeSetting.objects.update_or_create(
            key=key,
            defaults={
                'development_value': value,
                'value_type': value_type,
                'is_secret': is_secret,
                'description': description,
            },
        )
        restored += 1
    return restored

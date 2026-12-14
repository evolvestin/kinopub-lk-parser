from django.conf import settings
from django.core.management.utils import get_random_secret_key
from django.core.management.base import BaseCommand

from app.models import RuntimeSetting
from app.runtime_bootstrap import (
    export_runtime_bootstrap_files,
    import_runtime_settings_snapshot,
)
from app.runtime_config import RUNTIME_SETTING_TYPES, SECRET_RUNTIME_SETTINGS


class Command(BaseCommand):
    help = 'Seed missing environment-specific runtime settings from current defaults.'

    def handle(self, *args, **options):
        environment = settings.ENVIRONMENT
        restored = import_runtime_settings_snapshot(environment)
        created = 0

        for key, value_type in RUNTIME_SETTING_TYPES.items():
            value = getattr(settings, key, None)
            if value is None:
                continue
            if key == 'SECRET_KEY' and value == 'django-insecure-fallback-key-for-dev':
                value = get_random_secret_key()

            if isinstance(value, bool):
                stored_value = 'true' if value else 'false'
            else:
                stored_value = str(value)

            defaults = {
                'production_value': stored_value if environment == 'PROD' else '',
                'development_value': stored_value if environment == 'DEV' else '',
                'value_type': value_type,
                'is_secret': key in SECRET_RUNTIME_SETTINGS,
            }
            _setting, was_created = RuntimeSetting.objects.get_or_create(
                key=key,
                defaults=defaults,
            )
            created += int(was_created)

        self.stdout.write(
            self.style.SUCCESS(
                f'Restored {restored} local and seeded {created} missing runtime setting(s) '
                f'for {environment}.'
            )
        )
        export_runtime_bootstrap_files(environment)

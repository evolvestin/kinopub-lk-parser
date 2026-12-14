"""Load environment-specific application settings from the database."""

import logging

from django.conf import settings
from django.db import OperationalError, ProgrammingError


RUNTIME_SETTING_TYPES = {
    'ALLOWED_SENDER': 'string',
    'BOT_API_SEND_TIMEOUT': 'integer',
    'BOT_TOKEN': 'string',
    'BROWSER_GATEWAY_TASK_TIMEOUT_SECONDS': 'integer',
    'BROWSER_GATEWAY_TOKEN': 'string',
    'BROWSER_GATEWAY_URL': 'string',
    'CODES_CHANNEL_ID': 'string',
    'DB_BACKUP_FILENAME': 'string',
    'DEV_CHANNEL_ID': 'string',
    'DJANGO_SUPERUSER_EMAIL': 'string',
    'DJANGO_SUPERUSER_PASSWORD': 'string',
    'DJANGO_SUPERUSER_USERNAME': 'string',
    'GMAIL_EMAIL': 'string',
    'GMAIL_PASSWORD': 'string',
    'HISTORY_CHANNEL_ID': 'string',
    'KINOPUB_AUX_LOGIN': 'string',
    'KINOPUB_AUX_PASSWORD': 'string',
    'KINOPUB_BROWSER_FALLBACK_ENABLED': 'boolean',
    'KINOPUB_BROWSER_FALLBACK_NOTIFY_TTL': 'integer',
    'KINOPUB_CODE_API_TOKEN': 'string',
    'KINOPUB_FORCE_BROWSER_FALLBACK': 'boolean',
    'KINOPUB_HTTP_ENABLED': 'boolean',
    'KINOPUB_HTTP_IMPERSONATE': 'string',
    'KINOPUB_HTTP_LOGIN_TIMEOUT_SECONDS': 'integer',
    'KINOPUB_HTTP_SESSION_DIR': 'string',
    'KINOPUB_HTTP_TIMEOUT_SECONDS': 'integer',
    'KINOPUB_LOGIN': 'string',
    'KINOPUB_PASSWORD': 'string',
    'LOG_CHANNEL_ID': 'string',
    'METRICS_STATEMENT_TIMEOUT_MS': 'integer',
    'POISKKINO_API_KEY': 'string',
    'POSTER_BASE_URL': 'string',
    'PUBLIC_ARTICLE_API_TOKEN': 'string',
    'PUBLIC_OFFER_URL': 'string',
    'PUBLIC_SITE_URL': 'string',
    'SECRET_KEY': 'string',
    'SITE_AUX_URL': 'string',
    'SITE_URL': 'string',
    'TELEGRAM_BACKUP_DUMP_MAX_MBPS': 'integer',
    'TELEGRAM_BACKUP_ENABLED': 'boolean',
    'TELEGRAM_API_ID': 'string',
    'TELEGRAM_API_HASH': 'string',
    'TELEGRAM_WIDGETS_ENABLED': 'boolean',
    'TMDB_API_KEY': 'string',
    'TMDB_PROXY': 'string',
    'USER_MANAGEMENT_CHANNEL_ID': 'string',
    'WEBAPP_PUBLIC_URL': 'string',
    'WEBAPP_SHORT_NAME': 'string',
}

SECRET_RUNTIME_SETTINGS = frozenset(
    {
        'BROWSER_GATEWAY_TOKEN',
        'BOT_TOKEN',
        'DJANGO_SUPERUSER_PASSWORD',
        'GMAIL_PASSWORD',
        'GMAIL_EMAIL',
        'KINOPUB_AUX_LOGIN',
        'KINOPUB_AUX_PASSWORD',
        'KINOPUB_CODE_API_TOKEN',
        'KINOPUB_LOGIN',
        'KINOPUB_PASSWORD',
        'POISKKINO_API_KEY',
        'PUBLIC_ARTICLE_API_TOKEN',
        'SECRET_KEY',
        'TMDB_API_KEY',
        'TMDB_PROXY',
        'TELEGRAM_API_ID',
        'TELEGRAM_API_HASH',
    }
)

_INSECURE_DJANGO_SECRET = 'django-insecure-fallback-key-for-dev'

BOT_PUBLIC_RUNTIME_KEYS = frozenset(
    {
        'CODES_CHANNEL_ID',
        'DEV_CHANNEL_ID',
        'HISTORY_CHANNEL_ID',
        'LOG_CHANNEL_ID',
        'SITE_AUX_URL',
        'TELEGRAM_WIDGETS_ENABLED',
        'USER_MANAGEMENT_CHANNEL_ID',
        'WEBAPP_PUBLIC_URL',
        'WEBAPP_SHORT_NAME',
    }
)


def load_runtime_settings():
    """Apply rows for the current ENVIRONMENT before application modules load."""
    environment = getattr(settings, 'ENVIRONMENT', None)
    if environment not in {'DEV', 'PROD'}:
        return 0

    try:
        from app.models import RuntimeSetting

        rows = RuntimeSetting.objects.all()
        loaded = 0
        for row in rows:
            expected_type = RUNTIME_SETTING_TYPES.get(row.key)
            if expected_type is None or row.value_type != expected_type:
                continue
            selected_value = row.value_for_environment(environment)
            if row.key == 'SECRET_KEY' and selected_value == _INSECURE_DJANGO_SECRET:
                continue
            try:
                value = row.typed_value(environment)
            except (TypeError, ValueError):
                logging.getLogger(__name__).warning(
                    'Ignoring runtime setting with invalid type: %s', row.key
                )
                continue
            setattr(settings._wrapped, row.key, value)
            if row.key == 'WEBAPP_PUBLIC_URL' and value:
                trusted_origin = value.rstrip('/')
                if trusted_origin not in settings.CSRF_TRUSTED_ORIGINS:
                    settings.CSRF_TRUSTED_ORIGINS.append(trusted_origin)
            elif row.key == 'DB_BACKUP_FILENAME':
                settings._wrapped.TELEGRAM_BACKUP_SOURCE_FILENAME = value
            loaded += 1
        return loaded
    except (OperationalError, ProgrammingError):
        # The table does not exist while the initial migration command boots.
        logging.getLogger(__name__).debug('Runtime configuration table is not available yet')
        return 0

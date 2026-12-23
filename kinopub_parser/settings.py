import logging
import os
import re
import socket
import sys
from pathlib import Path

from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from django.contrib.staticfiles.storage import StaticFilesStorage
from dotenv import load_dotenv
from whitenoise.storage import CompressedManifestStaticFilesStorage

BASE_DIR = Path(__file__).resolve().parent.parent
if not os.getenv('ENVIRONMENT'):
    load_dotenv(BASE_DIR / '.env')
if os.path.isdir('/data'):
    data_dir = Path('/data')
else:
    data_dir = BASE_DIR / 'data'
os.makedirs(data_dir, exist_ok=True)


def _env_bool(name, default=False):
    return os.getenv(name, str(default)).strip().lower() in {'1', 'true', 'yes', 'on'}


DB_BACKUP_FILENAME = os.getenv('DB_BACKUP_FILENAME', 'data.json')

ENVIRONMENT = os.getenv('ENVIRONMENT', 'DEV').strip().upper()
if ENVIRONMENT not in {'DEV', 'PROD'}:
    raise ImproperlyConfigured('ENVIRONMENT must be DEV or PROD')

DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000
DATA_UPLOAD_MAX_MEMORY_SIZE = 10485760

LOCAL_RUN = False
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'django-insecure-fallback-key-for-dev')
DEBUG = ENVIRONMENT == 'DEV'
ALLOWED_HOSTS = ['*']
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

_web_port = os.getenv('WEB_PORT', '8012')
CSRF_TRUSTED_ORIGINS = [
    f'http://localhost:{_web_port}',
    f'http://127.0.0.1:{_web_port}',
]

if WEBAPP_PUBLIC_URL := os.getenv('WEBAPP_PUBLIC_URL'):
    clean_url = WEBAPP_PUBLIC_URL.rstrip('/')
    if clean_url not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(clean_url)

PUBLIC_SITE_URL = os.getenv('PUBLIC_SITE_URL', os.getenv('WEBAPP_PUBLIC_URL', '')).strip().rstrip('/')

TIME_ZONE = 'UTC'
USE_TZ = True
USE_I18N = True
FORMAT_MODULE_PATH = ['kinopub_parser.formats']
LANGUAGE_CODE = 'en'

INSTALLED_APPS = [
    'daphne',
    'django.contrib.postgres',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django_vite',
    'app',
    'channels',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'app.middleware.NoIndexMiddleware',
    'app.middleware.PublicCanonicalHostMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG:
    # Middleware для исправления хоста Vite должен идти после CommonMiddleware
    MIDDLEWARE.insert(4, 'app.middleware.ViteHostMiddleware')

if not DEBUG:
    MIDDLEWARE.insert(1, 'whitenoise.middleware.WhiteNoiseMiddleware')

ROOT_URLCONF = 'kinopub_parser.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'debug': DEBUG,
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'app.context_processors.version_processor',
            ],
        },
    },
]

DB_PATH = data_dir / DB_BACKUP_FILENAME
if 'runparserlocal' in sys.argv:
    LOCAL_RUN = True
    logging.info(
        '"runparserlocal" command detected. Database will be handled via temporary container.'
    )
    # Устанавливаем параметры по умолчанию для локального запуска
    # Реальные параметры подключения будут установлены динамически внутри команды runparserlocal
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': 'postgres',
            'USER': 'postgres',
            'PASSWORD': 'temporary_secret',
            'HOST': '127.0.0.1',
            'PORT': '54320',
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('POSTGRES_DB', 'kinopub_db'),
            'USER': os.getenv('POSTGRES_USER', 'kinopub_user'),
            'PASSWORD': os.getenv('POSTGRES_PASSWORD'),
            'HOST': os.getenv('POSTGRES_HOST', 'db'),
            'PORT': os.getenv('POSTGRES_PORT', '5432'),
        }
    }

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
X_FRAME_OPTIONS = 'SAMEORIGIN'
SILENCED_SYSTEM_CHECKS = ['security.W019']

STATIC_URL = 'static/'
STATIC_ROOT = data_dir / 'staticfiles'

DJANGO_VITE = {
    'default': {
        'dev_mode': DEBUG and os.getenv('VITE_DEV_MODE', 'True').lower() == 'true',
        'manifest_path': str(STATIC_ROOT / 'manifest.json'),
        'dev_server_host': 'dynamic-vite-host.internal' if DEBUG else None,
        'dev_server_port': 5173 if DEBUG else None,
    }
}


class SafeCompressedManifestStaticFilesStorage(CompressedManifestStaticFilesStorage):
    def url(self, name, force=False):
        # Vite already fingerprints its bundle names. Rehashing the entry URL
        # breaks module identity: dynamic chunks import the original filename.
        if re.fullmatch(r'assets/[A-Za-z0-9._-]+-[A-Za-z0-9_-]{8}\.(?:js|css)', name):
            return StaticFilesStorage.url(self, name)
        return super().url(name, force=force)

    def stored_name(self, name):
        try:
            return super().stored_name(name)
        except ValueError:
            return name


if DEBUG:
    WHITENOISE_MAX_AGE = 0
    WHITENOISE_AUTOREFRESH = True
    WHITENOISE_USE_FINDERS = True
    STORAGES = {
        'staticfiles': {
            'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
        },
    }
else:
    WHITENOISE_MAX_AGE = 31536000
    WHITENOISE_AUTOREFRESH = False
    WHITENOISE_USE_FINDERS = False
    STORAGES = {
        'staticfiles': {
            'BACKEND': 'kinopub_parser.settings.SafeCompressedManifestStaticFilesStorage',
        },
    }

WHITENOISE_USE_FINDERS = DEBUG
WHITENOISE_AUTOREFRESH = DEBUG

STATICFILES_DIRS = []
static_src = BASE_DIR / 'kinopub_parser' / 'static'
if static_src.exists():
    STATICFILES_DIRS.append(static_src)

DJANGO_VITE_ASSETS_PATH = Path('/home/app/frontend_dist_backup')

if not DJANGO_VITE_ASSETS_PATH.exists():
    DJANGO_VITE_ASSETS_PATH = BASE_DIR / 'frontend_webapp' / 'dist'

if DJANGO_VITE_ASSETS_PATH.exists():
    STATICFILES_DIRS.append(DJANGO_VITE_ASSETS_PATH)

ASGI_APPLICATION = 'kinopub_parser.asgi.application'

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {
            'hosts': [('redis', 6379)],
        },
    },
}

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': 'redis://redis:6379/1',
    }
}


if DEBUG:
    WEBSOCKET_URL = '/ws/logs/'
    WEBSOCKET_PORT = ''
else:
    WEBSOCKET_URL = '/ws/logs/'
    WEBSOCKET_PORT = ''

CELERY_BROKER_URL = 'redis://redis:6379/0'
CELERY_RESULT_BACKEND = 'redis://redis:6379/0'
# Give Django worker children time to initialize under production load.
CELERY_WORKER_PROC_ALIVE_TIMEOUT = 30.0
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_ALWAYS_EAGER = False
METRICS_STATEMENT_TIMEOUT_MS = max(
    1000, int(os.getenv('METRICS_STATEMENT_TIMEOUT_MS', '300000'))
)

GMAIL_EMAIL = os.getenv('GMAIL_EMAIL')
GMAIL_PASSWORD = os.getenv('GMAIL_PASSWORD')
ALLOWED_SENDER = os.getenv('ALLOWED_SENDER')
IMAP_HOST = 'imap.gmail.com'
IMAP_FOLDER = 'INBOX'
MARK_AS_SEEN = True

# --- Bot Integration Config ---
BOT_API_HOST = os.getenv('BOT_API_HOST', 'telegram-bot')
BOT_API_PORT = int(os.getenv('BOT_API_PORT', 8081))
BOT_TOKEN = os.getenv('BOT_TOKEN')
BACKUP_BOT_TOKEN = os.getenv('BACKUP_BOT_TOKEN') or BOT_TOKEN
PUBLIC_ARTICLE_API_TOKEN = os.getenv('PUBLIC_ARTICLE_API_TOKEN', '')
PUBLIC_ARTICLE_MEDIA_ROOT = BASE_DIR / 'content' / 'public-articles' / 'assets'
CODES_CHANNEL_ID = os.getenv('CODES_CHANNEL_ID')
USER_MANAGEMENT_CHANNEL_ID = os.getenv('USER_MANAGEMENT_CHANNEL_ID')
HISTORY_CHANNEL_ID = os.getenv('HISTORY_CHANNEL_ID')
DEV_CHANNEL_ID = os.getenv('DEV_CHANNEL_ID')
LOG_CHANNEL_ID = os.getenv('LOG_CHANNEL_ID')
TELEGRAM_WIDGETS_ENABLED = _env_bool('TELEGRAM_WIDGETS_ENABLED', False)
# PostgreSQL backups use the existing KinoPub bot.  The target channel and
# transport settings are deployment constants; only the Telegram API
# application credentials are needed in .env for the local Bot API service.
TELEGRAM_BACKUP_ENABLED = _env_bool('TELEGRAM_BACKUP_ENABLED', ENVIRONMENT == 'PROD')
TELEGRAM_BACKUP_CHAT_ID = -1004321355963
TELEGRAM_BACKUP_API_BASE_URL = 'http://telegram-bot-api:8081'
TELEGRAM_BACKUP_LOCAL_FILE_MODE = True
TELEGRAM_BACKUP_SHARED_DIR = str(data_dir / 'telegram-backups')
TELEGRAM_BACKUP_PART_SIZE_BYTES = 1_900 * 1024 * 1024
TELEGRAM_BACKUP_SOURCE_FILENAME = DB_BACKUP_FILENAME
TELEGRAM_BACKUP_DUMP_MAX_MBPS = max(1, int(os.getenv('TELEGRAM_BACKUP_DUMP_MAX_MBPS', '8')))
TELEGRAM_API_ID = os.getenv('TELEGRAM_API_ID', '').strip()
TELEGRAM_API_HASH = os.getenv('TELEGRAM_API_HASH', '').strip()

LOG_IGNORE_PATTERNS = [
    'Connection reset by peer',
    'RemoteDisconnected',
    'over capacity',
    'Application instance',
    'took too long to shut down',
]

# --- History Parser Config (Main Account) ---
KINOPUB_LOGIN = os.getenv('KINOPUB_LOGIN')
KINOPUB_PASSWORD = os.getenv('KINOPUB_PASSWORD')
SITE_URL = os.getenv('SITE_URL')

# --- Auxiliary Account Config (For aggressive tasks) ---
KINOPUB_AUX_LOGIN = os.getenv('KINOPUB_AUX_LOGIN')
KINOPUB_AUX_PASSWORD = os.getenv('KINOPUB_AUX_PASSWORD')
SITE_AUX_URL = os.getenv('SITE_AUX_URL')
BROWSER_GATEWAY_URL = os.getenv('BROWSER_GATEWAY_URL', '').strip()
BROWSER_GATEWAY_TOKEN = os.getenv('BROWSER_GATEWAY_TOKEN', '').strip()
BROWSER_GATEWAY_TASK_TIMEOUT_SECONDS = int(os.getenv('BROWSER_GATEWAY_TASK_TIMEOUT_SECONDS', '900'))


# HTTP is the primary KinoPub transport.  Asset Hub remains available as an
# automatic fallback, and can be forced for an incident or a controlled test.
# Keep browser-only mode as the safe rollout default until the Asset Hub
# fallback has been observed in production. Set KINOPUB_HTTP_ENABLED=true to
# enable the HTTP transport explicitly.
KINOPUB_HTTP_ENABLED = _env_bool('KINOPUB_HTTP_ENABLED', False)
KINOPUB_FORCE_BROWSER_FALLBACK = _env_bool(
    'KINOPUB_FORCE_BROWSER_FALLBACK',
    _env_bool('KINOPUB_USE_BROWSER_FALLBACK', False),
)
KINOPUB_BROWSER_FALLBACK_ENABLED = _env_bool('KINOPUB_BROWSER_FALLBACK_ENABLED', True)
KINOPUB_HTTP_TIMEOUT_SECONDS = int(os.getenv('KINOPUB_HTTP_TIMEOUT_SECONDS', '30'))
KINOPUB_HTTP_LOGIN_TIMEOUT_SECONDS = int(os.getenv('KINOPUB_HTTP_LOGIN_TIMEOUT_SECONDS', '180'))
KINOPUB_HTTP_SESSION_DIR = os.getenv('KINOPUB_HTTP_SESSION_DIR', '/data/kinopub-http-sessions')
KINOPUB_HTTP_IMPERSONATE = os.getenv('KINOPUB_HTTP_IMPERSONATE', 'chrome').strip() or 'chrome'
KINOPUB_BROWSER_FALLBACK_NOTIFY_TTL = int(
    os.getenv('KINOPUB_BROWSER_FALLBACK_NOTIFY_TTL', str(6 * 60 * 60))
)
# Existing deployments already share the gateway token with trusted internal
# services. A dedicated token is preferred, while this fallback keeps the new
# endpoint usable without another secret-rotation step.
KINOPUB_CODE_API_TOKEN = (
    os.getenv('KINOPUB_CODE_API_TOKEN', '').strip() or BROWSER_GATEWAY_TOKEN
)

POSTER_BASE_URL = os.getenv('POSTER_BASE_URL', 'https://google.com/')
TMDB_API_KEY = os.getenv('TMDB_API_KEY')
TMDB_API_BASE_URL = os.getenv('TMDB_API_BASE_URL', 'https://api.themoviedb.org/3').rstrip('/')
TMDB_PROXY = os.getenv('TMDB_PROXY') or os.getenv('HTTPS_PROXY') or os.getenv('HTTP_PROXY')
POISKKINO_API_KEY = os.getenv('POISKKINO_API_KEY')
IMDB_DATASET_BASE_URL = os.getenv('IMDB_DATASET_BASE_URL', 'https://datasets.imdbws.com')

# --- App Core Config ---
_hostname = socket.gethostname()

REGEX_CODE = r'\d{6}'
CODE_LIFETIME_MINUTES = 15
_heartbeat_base = os.getenv('HEARTBEAT_FILE', str(data_dir / 'heartbeat'))
# These names are logical service identities, not container hostnames. Docker
# assigns a new hostname whenever a service is recreated.
HEARTBEAT_SERVICES = (
    'email-listener',
    'health-monitor',
)
HEARTBEAT_FILES = {
    service: f'{_heartbeat_base}_{service}' for service in HEARTBEAT_SERVICES
}
HEARTBEAT_FILE = f'{_heartbeat_base}_{_hostname}'
HEARTBEAT_DIR = Path(_heartbeat_base).parent
REQUEST_TIMEOUT = 10
# Sending a split log may include several Telegram API retries. Keep this
# timeout separate from ordinary internal API requests to avoid false failures.
BOT_API_SEND_TIMEOUT = int(os.getenv('BOT_API_SEND_TIMEOUT', '90'))
IMAP_TIMEOUT = 30
IDLE_TIMEOUT = 25
MAX_RETRIES = 5
RECONNECT_DELAY = 15
EXPIRATION_CHECK_INTERVAL_SECONDS = 20
LOG_RETENTION_DAYS = 90
LOG_DELETION_INTERVAL_HOURS = 24

# --- Full Catalog Scan Config ---
FULL_SCAN_PAGE_DELAY_SECONDS = 1
FULL_SCAN_RESUME_WINDOW_HOURS = 24

# --- Logging ---
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').upper()
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '%(asctime)s [%(levelname)s] %(module)s: %(message)s',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'database': {
            'class': 'app.log_handler.DatabaseLogHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console', 'database'],
        'level': LOG_LEVEL,
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'database'],
            'level': 'WARNING',
            'propagate': False,
        },
        'celery': {
            'handlers': ['console', 'database'],
            'level': 'WARNING',
            'propagate': False,
        },
        'app': {
            'handlers': ['console', 'database'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
    },
}


class MultiSchedule:
    def __init__(self, *schedules):
        self.schedules = schedules

    def is_due(self, last_run_at):
        due_results = []
        delays = []
        for s in self.schedules:
            if s is None:
                continue
            is_due, delay = s.is_due(last_run_at)
            due_results.append(is_due)
            delays.append(delay)
        return any(due_results), min(delays)

    def remaining_estimate(self, last_run_at):
        return min(s.remaining_estimate(last_run_at) for s in self.schedules if s is not None)

    def now(self):
        return self.schedules[0].now()

    def __repr__(self):
        return ' | '.join(repr(s) for s in self.schedules)


CELERY_TASK_ROUTES = {
    'app.tasks.update_site_metrics_task': {'queue': 'metrics'},
    'app.tasks.request_site_metrics_snapshot_task': {'queue': 'metrics'},
    'app.tasks.initialize_global_metric_summaries_task': {'queue': 'metrics'},
    'app.tasks.refresh_user_stats_aggregate_task': {'queue': 'metrics'},
    'app.tasks.fetch_person_photos_task': {'queue': 'metrics'},
    # Cache warming scans the same large tables as snapshot generation. Keep
    # it on the single metrics worker so it cannot compete with a snapshot.
    'app.tasks.warm_metrics_caches_task': {'queue': 'metrics'},
    'app.tasks.warm_duplicate_photo_urls_task': {'queue': 'metrics'},
    'app.tasks.warm_person_metric_pages_task': {'queue': 'metrics'},
}

CELERY_BEAT_SCHEDULE = {
    'expire_codes': {
        'task': 'app.tasks.expire_codes_task',
        'schedule': crontab(),  # Каждую минуту
    },
    'cleanup_old_data': {
        'task': 'app.tasks.cleanup_old_data_task',
        'schedule': crontab(minute=0, hour=0),  # every 24 hours
    },
    'process_errors': {
        'task': 'app.tasks.process_errors_task',
        'schedule': crontab(minute='*/1'),  # Проверяем каждую минуту (отправка раз в 10 мин)
    },
    'update_site_metrics': {
        'task': 'app.tasks.request_site_metrics_snapshot_task',
        # Keep the hourly frequency, but move the 12:00 run after the
        # 12:00 Poiskkino refresh (which normally finishes around :40).
        'schedule': MultiSchedule(
            crontab(minute=10, hour='0-11,13-23'),
            crontab(minute=50, hour=12),
        ),
        # Do not let an old snapshot wait in the metrics queue and run after
        # the next hourly snapshot has already become more useful.
        'options': {'queue': 'metrics', 'expires': 600},
    },
}

if ENVIRONMENT == 'PROD':
    CELERY_BEAT_SCHEDULE.update(
        {
            'sync_series_participation': {
                'task': 'app.tasks.sync_series_participation_task',
                'schedule': crontab(minute=35),
                'options': {'queue': 'metrics', 'expires': 1800},
            },
            'repair_series_episode_crew': {
                'task': 'app.tasks.repair_series_episode_crew_task',
                'schedule': crontab(minute=42),
                'options': {'queue': 'metrics', 'expires': 1800},
            },
            'link_series_person_identities': {
                'task': 'app.tasks.link_series_person_identities_task',
                'schedule': crontab(minute=50),
                'options': {'queue': 'metrics', 'expires': 300},
            },
            'link_series_tmdb_ids': {
                'task': 'app.tasks.link_series_tmdb_ids_task',
                'schedule': crontab(minute=20),
                'options': {'queue': 'metrics', 'expires': 300},
            },
            'verify_series_tmdb_links': {
                'task': 'app.tasks.verify_series_tmdb_links_task',
                'schedule': crontab(minute=25),
                'options': {'queue': 'metrics', 'expires': 300},
            },
            'merge_verified_series_duplicates': {
                'task': 'app.tasks.merge_verified_series_duplicates_task',
                'schedule': crontab(hour=3, minute=15),
                'options': {'queue': 'metrics', 'expires': 1800},
            },
            'process_queues': {
                'task': 'app.tasks.process_queues_task',
                'schedule': crontab(minute='*/15'),  # Каждые 15 минут
            },
            'auto_enqueue_missing_metadata': {
                'task': 'app.tasks.auto_enqueue_missing_metadata_task',
                'schedule': crontab(minute=5, hour=9),  # every 24 hours
            },
            'run_history_parser': {
                'task': 'app.tasks.run_history_parser_task',
                # Keep the history checks exactly on the established schedule.
                'schedule': MultiSchedule(
                    crontab(minute=0, hour='0,5,7,11,14-23'), crontab(minute=30, hour='20-22')
                ),
            },
            'run_daily_sync': {
                'task': 'app.tasks.run_daily_sync_task',
                'schedule': crontab(minute=0, hour=4),
            },
            'run_gap_scanner': {
                'task': 'app.tasks.run_gap_scanner_task',
                'schedule': crontab(minute=0, hour=3, day_of_month='1'),
            },
            'fetch_person_photos': {
                'task': 'app.tasks.fetch_person_photos_task',
                # A run takes 17-23 minutes in production, so an hourly run
                # leaves enough room before the next batch.
                'schedule': crontab(minute=15),
            },
            'sync_poiskkino_ratings': {
                'task': 'app.tasks.sync_poiskkino_ratings_task',
                # Observed runtime is about 37 minutes. Keep it between the
                # 11:00 and 14:00 history-parser windows.
                'schedule': crontab(minute=0, hour=12),
            },
            'sync_imdb_data': {
                'task': 'app.tasks.sync_imdb_data_task',
                # IMDb can take more than five hours. It must finish before
                # the noon Poiskkino refresh, which uses the same rating lock.
                'schedule': crontab(minute=0, hour=2),
            },
            'run_new_episodes': {
                'task': 'app.tasks.run_new_episodes_task',
                # This task sends user notifications; keep checks in daytime.
                'schedule': crontab(minute=20, hour='8-21'),
            },
            'enrich_tmdb_shows': {
                'task': 'app.tasks.enrich_tmdb_shows_task',
                # Run hourly while the backlog is active. Expiry prevents
                # missed windows from piling up behind a busy worker.
                'schedule': crontab(minute=0),
                'kwargs': {'limit': 9000},
                'options': {'expires': 1700},
            },
        }
    )


# --- Config Validation ---
logging.info('Base configuration loaded for %s.', ENVIRONMENT)

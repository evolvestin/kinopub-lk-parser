import os
from logging.config import dictConfig

from celery import Celery
from celery.signals import beat_init, setup_logging, worker_process_init
from django.conf import settings

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'kinopub_parser.settings')


@worker_process_init.connect
def load_worker_runtime_settings(**kwargs):
    from app.runtime_config import load_runtime_settings

    try:
        load_runtime_settings()
    except RuntimeError as exc:
        # A cursor iterator can be interrupted while the worker is starting.
        # Retry this specific generator failure before accepting tasks.
        if not isinstance(exc.__cause__, StopIteration):
            raise
        load_runtime_settings()


@beat_init.connect
def load_beat_runtime_settings(**kwargs):
    from app.runtime_config import load_runtime_settings

    load_runtime_settings()


@setup_logging.connect
def config_loggers(*args, **kwargs):
    dictConfig(settings.LOGGING)


celery_app = Celery('kinopub_parser')
celery_app.config_from_object('django.conf:settings', namespace='CELERY')
celery_app.autodiscover_tasks()

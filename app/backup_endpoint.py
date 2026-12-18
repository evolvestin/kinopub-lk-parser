"""Public signal for the existing database backup task."""

import logging
import uuid

from celery import current_app
from django.conf import settings
from django.http import JsonResponse
from redis import Redis

logger = logging.getLogger(__name__)
BACKUP_STATE_KEY = 'kinopub:backup-signal:v1'
COOLDOWN_SECONDS = 86100

_RESERVE = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    redis.call('HSET', KEYS[1], 'reservation_id', ARGV[2])
    redis.call('EXPIRE', KEYS[1], ARGV[1])
    return 1
end
return 0
"""
_RECORD = """
if redis.call('HGET', KEYS[1], 'reservation_id') == ARGV[1] then
    redis.call('HSET', KEYS[1], 'duration_seconds', ARGV[2])
    return 1
end
return 0
"""


def _redis():
    return Redis.from_url(settings.CACHES['default']['LOCATION'], socket_timeout=2,
                          socket_connect_timeout=2)


def record_backup_duration(reservation_id, duration):
    """Only update the matching live reservation, preserving its TTL."""
    with _redis() as client:
        client.eval(_RECORD, 1, BACKUP_STATE_KEY, reservation_id, duration)


def backup_signal(request):
    duration = None
    try:
        reservation_id = uuid.uuid4().hex
        with _redis() as client:
            created = client.eval(_RESERVE, 1, BACKUP_STATE_KEY, COOLDOWN_SECONDS, reservation_id)
            if created:
                try:
                    current_app.send_task('app.tasks.backup_database', args=[reservation_id],
                                          retry=False)
                except Exception:
                    logger.exception('Could not enqueue backup signal')
            raw = client.hget(BACKUP_STATE_KEY, 'duration_seconds')
            if raw is not None:
                duration = float(raw)
    except Exception:
        logger.exception('Could not access backup signal state')
    response = JsonResponse({'duration_seconds': duration})
    response['Cache-Control'] = 'no-store'
    return response

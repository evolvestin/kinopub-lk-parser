"""Public signal for the existing database backup task."""

import logging

from celery import current_app
from django.conf import settings
from django.http import JsonResponse
from redis import Redis

logger = logging.getLogger(__name__)
BACKUP_STATE_KEY = 'kinopub:backup-signal:v1'
COOLDOWN_SECONDS = 86100

_STATE = """
local now = tonumber(redis.call('TIME')[1])
local ttl = redis.call('TTL', KEYS[1])
if ttl >= 0 then
    if not redis.call('HGET', KEYS[1], 'next_allowed_at') then
        redis.call('HSET', KEYS[1], 'next_allowed_at', now + ttl)
    end
    redis.call('PERSIST', KEYS[1])
end
"""
_RESERVE = _STATE + """
local next_allowed = tonumber(redis.call('HGET', KEYS[1], 'next_allowed_at')) or 0
if now >= next_allowed then
    redis.call('HSET', KEYS[1], 'next_allowed_at', now + tonumber(ARGV[1]))
    return 1
end
return 0
"""
_RECORD = _STATE + "redis.call('HSET', KEYS[1], 'duration_seconds', ARGV[1]); return 1"


def _redis():
    return Redis.from_url(settings.CACHES['default']['LOCATION'], socket_timeout=2,
                          socket_connect_timeout=2)


def record_backup_duration(duration):
    """Update the last completed duration without changing the cooldown."""
    with _redis() as client:
        client.eval(_RECORD, 1, BACKUP_STATE_KEY, duration)


def backup_signal(request):
    duration = None
    try:
        with _redis() as client:
            created = client.eval(_RESERVE, 1, BACKUP_STATE_KEY, COOLDOWN_SECONDS)
            if created:
                try:
                    current_app.send_task('app.tasks.backup_database', retry=False)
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

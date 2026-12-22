import logging

import requests
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import DatabaseError

from app.services.person_photo_quarantine import quarantine_tmdb_photo_conflicts
from app.services.tmdb_client import SafeTMDBRequestError, get_tmdb_session
from app.utils import get_original_image_url

logger = logging.getLogger(__name__)


def fetch_person_photo_from_tmdb(person_instance) -> bool:
    """Fetch a photo only for an already identified TMDB person."""
    if not person_instance.tmdb_id:
        person_instance.is_photo_fetched = True
        person_instance.save(update_fields=['is_photo_fetched', 'updated_at'])
        return True
    if not settings.TMDB_API_KEY:
        logger.error('TMDB_API_KEY is not set.')
        return False

    key = settings.TMDB_API_KEY
    headers = {'Authorization': f'Bearer {key}'} if key.startswith('ey') else {}
    params = {} if headers else {'api_key': key}
    endpoint = f'{settings.TMDB_API_BASE_URL.rstrip("/")}/person/{person_instance.tmdb_id}'
    try:
        response = get_tmdb_session().get(endpoint, headers=headers, params=params, timeout=10)
        if response.status_code == 404:
            data = {}
        else:
            response.raise_for_status()
            data = response.json()
            if data.get('id') != person_instance.tmdb_id:
                logger.warning('Unexpected TMDB identity for person %s', person_instance.id)
                return False
        path = data.get('profile_path')
        photo = f'https://image.tmdb.org/t/p/w200{path}' if path else None
        if photo and person_instance.rejected_photos.filter(
            photo_url=get_original_image_url(photo)
        ).exists():
            photo = None
        previous = person_instance.tmdb_photo_url
        person_instance.tmdb_photo_url = photo
        person_instance.is_photo_fetched = True
        person_instance.save(update_fields=['tmdb_photo_url', 'is_photo_fetched', 'updated_at'])
        if photo != previous:
            quarantine_tmdb_photo_conflicts(person_instance.id)
        return True
    except SoftTimeLimitExceeded:
        raise
    except requests.RequestException as exc:
        raise SafeTMDBRequestError(exc) from None
    except DatabaseError:
        raise

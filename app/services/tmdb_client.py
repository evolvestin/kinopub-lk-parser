import logging

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.models import Country, Genre, Person, SeriesTmdbLink, Show, ShowCrew
from app.services.director_credit_reconciliation import record_tmdb_director_evidence
from app.services.person_matching import find_person_for_tmdb
from app.services.person_photo_quarantine import quarantine_tmdb_photo_conflicts
from app.services.reviewed_credit_exclusions import is_excluded_tmdb_credit
from app.services.show_duration import upsert_show_duration
from app.services.show_merge import merge_show_records
from app.services.show_identity import find_exact_show_content_match
from app.utils import normalize_country_name
from shared.constants import SERIES_TYPES, SHOW_TYPE_MAPPING, ShowType

logger = logging.getLogger(__name__)

TMDB_STATUS_MAPPING = {
    'Ended': 'Finished',
    'Canceled': 'Finished',
    'Returning Series': 'Ongoing',
    'In Production': 'Ongoing',
    'Planned': 'Pre Production',
    'Pilot': 'Pre Production',
    'Released': 'Finished',
    'Post Production': 'Post Production',
    'Rumored': 'Pre Production',
}

_tmdb_session = None


class SafeTMDBRequestError(requests.RequestException):
    """A TMDB error that carries status information without retaining its URL."""

    def __init__(self, error: requests.RequestException):
        self.status_code = getattr(getattr(error, 'response', None), 'status_code', None)
        message = type(error).__name__
        if self.status_code is not None:
            message += f' (HTTP {self.status_code})'
        super().__init__(message)


def safe_tmdb_error(error: Exception) -> str:
    """Describe a TMDB request failure without logging its credential-bearing URL."""
    if isinstance(error, SafeTMDBRequestError):
        return str(error)
    status_code = getattr(getattr(error, 'response', None), 'status_code', None)
    if status_code is not None:
        return f'{type(error).__name__} (HTTP {status_code})'
    return type(error).__name__


def _has_complete_tmdb_metadata(show: Show) -> bool:
    return bool(
        show.tmdb_poster_path
        and show.plot
        and show.year
        and show.genres.exists()
        and show.countries.exists()
        and ShowCrew.objects.filter(show_id=show.id).exists()
    )


def create_tmdb_session():
    session = requests.Session()
    proxy = settings.TMDB_PROXY
    if proxy:
        session.proxies = {
            'http': proxy,
            'https': proxy,
        }
    retry_strategy = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=['GET'],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session


def get_tmdb_session():
    global _tmdb_session
    if _tmdb_session is None:
        _tmdb_session = create_tmdb_session()
    return _tmdb_session


class TMDBClient:
    def __init__(self, session=None):
        self.api_key = settings.TMDB_API_KEY
        self.base_url = settings.TMDB_API_BASE_URL
        self.session = session or get_tmdb_session()

    def _get_headers_and_params(self) -> tuple[dict, dict]:
        headers = {}
        params = {'language': 'ru-RU'}
        if self.api_key:
            if self.api_key.startswith('ey'):
                headers['Authorization'] = f'Bearer {self.api_key}'
            else:
                params['api_key'] = self.api_key
        return headers, params

    def _get_catalog_json(self, path, extra_params=None):
        if not self.api_key:
            raise ValueError('TMDB API key is not configured')
        headers, params = self._get_headers_and_params()
        params.update(extra_params or {})
        try:
            response = self.session.get(
                f'{self.base_url}/{path}', headers=headers, params=params, timeout=15
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except requests.RequestException as error:
            raise SafeTMDBRequestError(error) from None

    def get_series_aggregate_credits(self, tmdb_id):
        return self._get_catalog_json(f'tv/{tmdb_id}/aggregate_credits')

    def get_series_title_evidence(self, tmdb_id):
        return self._get_catalog_json(f'tv/{tmdb_id}', {'append_to_response': 'alternative_titles'})

    def get_series_season(self, tmdb_id, season_number):
        return self._get_catalog_json(f'tv/{tmdb_id}/season/{season_number}')

    def get_series_episode(self, tmdb_id, season_number, episode_number):
        return self._get_catalog_json(f'tv/{tmdb_id}/season/{season_number}/episode/{episode_number}')

    def find_tv_by_title_imdb_id(self, imdb_id):
        """Resolve a series title identifier without consulting person identities."""
        headers, params = self._get_headers_and_params()
        params['external_source'] = 'imdb_id'
        try:
            response = self.session.get(
                f'{self.base_url}/find/{imdb_id}', headers=headers, params=params, timeout=15
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            results = response.json().get('tv_results', [])
            return results[0].get('id') if len(results) == 1 else None
        except requests.RequestException as error:
            raise SafeTMDBRequestError(error) from None

    def get_details(self, tmdb_id: int, media_type: str = 'movie') -> dict | None:
        if not self.api_key:
            return None
        endpoint = f'{self.base_url}/{media_type}/{tmdb_id}'
        headers, params = self._get_headers_and_params()
        params['append_to_response'] = 'external_ids,credits'

        try:
            response = self.session.get(endpoint, headers=headers, params=params, timeout=10)
            if response.status_code == 200:
                return response.json()
            elif response.status_code == 404:
                return None
            response.raise_for_status()
        except requests.RequestException as e:
            safe_error = SafeTMDBRequestError(e)
            logger.warning(
                'TMDB get_details request failed for %s/%s: %s',
                media_type,
                tmdb_id,
                safe_error,
            )
            raise safe_error from None
        return None

    def find_by_imdb_id(self, imdb_id: str) -> tuple[dict | None, str | None]:
        if not self.api_key or not imdb_id:
            return None, None
        endpoint = f'{self.base_url}/find/{imdb_id}'
        headers, params = self._get_headers_and_params()
        params['external_source'] = 'imdb_id'

        try:
            response = self.session.get(endpoint, headers=headers, params=params, timeout=10)
            if response.status_code == 200:
                data = response.json()
                movie_results = data.get('movie_results', [])
                if movie_results:
                    return movie_results[0], 'movie'
                tv_results = data.get('tv_results', [])
                if tv_results:
                    return tv_results[0], 'tv'
            elif response.status_code == 404:
                return None, None
            response.raise_for_status()
        except requests.RequestException as e:
            safe_error = SafeTMDBRequestError(e)
            logger.warning(
                'TMDB find_by_imdb_id request failed for %s: %s',
                imdb_id,
                safe_error,
            )
            raise safe_error from None
        return None, None


def _save_tmdb_person(person: Person, person_data: dict) -> Person:
    """Apply TMDB data without breaking the unique person identity mapping."""
    p_tmdb_id = person_data.get('id')
    identity_or_photo_changed = False
    if p_tmdb_id:
        # A matching row may have appeared after the initial lookup, or may be
        # an alias whose canonical parent was returned by name matching.
        existing = Person.objects.filter(tmdb_id=p_tmdb_id).first()
        if existing:
            person = existing
        elif not person.tmdb_id:
            person.tmdb_id = p_tmdb_id
            identity_or_photo_changed = True

    p_en_name = person_data.get('original_name')
    if p_en_name and not person.en_name:
        person.en_name = p_en_name

    profile_path = person_data.get('profile_path')
    if profile_path and not person.tmdb_photo_url:
        person.tmdb_photo_url = f'https://image.tmdb.org/t/p/w200{profile_path}'
        person.is_photo_fetched = True
        identity_or_photo_changed = True

    try:
        with transaction.atomic():
            person.save()
    except IntegrityError as exc:
        constraint_name = getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None)
        if constraint_name != 'app_person_tmdb_id_key' or not p_tmdb_id:
            raise

        # Another worker won the race between the lookup and save.  Reuse the
        # winner so this show can still be enriched successfully.
        existing = Person.objects.filter(tmdb_id=p_tmdb_id).first()
        if not existing:
            raise
        person = existing
        if p_en_name and not person.en_name:
            person.en_name = p_en_name
        identity_or_photo_changed = False
        if profile_path and not person.tmdb_photo_url:
            person.tmdb_photo_url = f'https://image.tmdb.org/t/p/w200{profile_path}'
            person.is_photo_fetched = True
            identity_or_photo_changed = True
        with transaction.atomic():
            person.save()

    if identity_or_photo_changed:
        quarantine_tmdb_photo_conflicts(person.id)

    return person


def sync_show_from_tmdb(
    show_id: int = None,
    tmdb_id: int = None,
    imdb_id: str = None,
    media_type: str = 'movie',
    imdb_lookup_result: tuple[dict | None, str | None] | None = None,
    imdb_lookup_performed: bool = False,
    tmdb_details: dict | None = None,
    tmdb_details_performed: bool = False,
) -> Show | None:
    resolved_type = (
        SHOW_TYPE_MAPPING[ShowType.SERIES]
        if media_type == 'tv'
        else SHOW_TYPE_MAPPING[ShowType.MOVIE]
    )
    show = None
    if show_id:
        show = Show.objects.filter(id=show_id).first()
    if not show and tmdb_id:
        show = Show.objects.filter(tmdb_id=tmdb_id, type=resolved_type).first()
    if not show and tmdb_id and media_type == 'tv':
        candidates = list(Show.objects.filter(tmdb_id=tmdb_id, type__in=SERIES_TYPES).order_by('pk')[:2])
        if len(candidates) == 1:
            show = candidates[0]
        elif candidates:
            return None
    if not show and tmdb_id and media_type == 'tv':
        links = SeriesTmdbLink.objects.filter(tmdb_id=tmdb_id, title_verified=True).select_related('show')
        link = links.order_by('-show__kinopub_id', 'show_id').first()
        if link:
            show = link.show
        elif SeriesTmdbLink.objects.filter(tmdb_id=tmdb_id, title_verified=False).exists():
            return None
    if not show and imdb_id:
        show = Show.objects.filter(imdb_id=imdb_id).first()

    client = TMDBClient()
    target_tmdb_id = tmdb_id or (show.tmdb_id if show else None)
    target_imdb_id = imdb_id or (show.imdb_id if show else None)

    if not target_tmdb_id and target_imdb_id:
        if imdb_lookup_performed:
            found_data, detected_type = imdb_lookup_result or (None, None)
        else:
            found_data, detected_type = client.find_by_imdb_id(target_imdb_id)
        if found_data:
            target_tmdb_id = found_data.get('id')
            if detected_type:
                media_type = detected_type
                resolved_type = (
                    SHOW_TYPE_MAPPING[ShowType.SERIES]
                    if media_type == 'tv'
                    else SHOW_TYPE_MAPPING[ShowType.MOVIE]
                )

    if not target_tmdb_id:
        return None

    if show and target_imdb_id and not show.tmdb_id:
        existing_tmdb_show = Show.objects.filter(
            tmdb_id=target_tmdb_id,
            type=resolved_type,
        ).first()
        if existing_tmdb_show and existing_tmdb_show.id != show.id:
            if show.kinopub_id and not existing_tmdb_show.kinopub_id:
                canonical_id, duplicate_id = show.id, existing_tmdb_show.id
            else:
                canonical_id, duplicate_id = existing_tmdb_show.id, show.id
            merge_show_records(
                canonical_id,
                duplicate_id,
                preferred_imdb_id=target_imdb_id,
            )
            show = Show.objects.get(pk=canonical_id)
            if _has_complete_tmdb_metadata(show):
                return show
            target_tmdb_id = show.tmdb_id or target_tmdb_id

    details = (
        tmdb_details
        if tmdb_details_performed
        else client.get_details(target_tmdb_id, media_type=media_type)
    )
    if not details:
        return None

    external_ids = details.get('external_ids', {})
    found_imdb_id = external_ids.get('imdb_id') or target_imdb_id
    raw_title = details.get('title') or details.get('name')
    raw_orig_title = details.get('original_title') or details.get('original_name')
    overview = details.get('overview')
    content_identity_conflict = False

    if found_imdb_id:
        show_with_imdb = Show.objects.filter(imdb_id=found_imdb_id).first()
        if show_with_imdb and show and show_with_imdb.id != show.id:
            if show_with_imdb.kinopub_id and not show.kinopub_id:
                canonical_id, duplicate_id = show_with_imdb.id, show.id
            elif show.kinopub_id and not show_with_imdb.kinopub_id:
                canonical_id, duplicate_id = show.id, show_with_imdb.id
            else:
                canonical_id, duplicate_id = show_with_imdb.id, show.id
            canonical_show = Show.objects.get(pk=canonical_id)
            duplicate_show = Show.objects.get(pk=duplicate_id)
            has_tmdb_conflict = (
                canonical_show.tmdb_id not in (None, '')
                and duplicate_show.tmdb_id not in (None, '')
                and canonical_show.tmdb_id != duplicate_show.tmdb_id
            )
            merge_show_records(
                canonical_id,
                duplicate_id,
                allow_tmdb_conflict=has_tmdb_conflict,
                preferred_imdb_id=found_imdb_id,
            )
            show = Show.objects.get(pk=canonical_id)
            # The fetched TMDB row may be a duplicate identity. Keep the
            # canonical row's existing TMDB ID after the merge.
            target_tmdb_id = show.tmdb_id or target_tmdb_id
        elif not show:
            show = show_with_imdb

    # TMDB and KinoPub may publish different release years for the same title.
    # Once details are available, use an unambiguous title/original-title/plot
    # match as a fallback when one source identifier is missing. Explicit IMDb
    # disagreement always wins and blocks this fallback.
    content_match = None
    if show and not show.kinopub_id:
        content_match = find_exact_show_content_match(
            raw_title,
            raw_orig_title,
            resolved_type,
            plot=overview,
            exclude_id=show.id,
        )
    elif not show:
        content_match = find_exact_show_content_match(
            raw_title,
            raw_orig_title,
            resolved_type,
            plot=overview,
        )

    if content_match:
        imdb_identity_conflict = bool(
            found_imdb_id
            and content_match.imdb_id
            and found_imdb_id != content_match.imdb_id
        )
        tmdb_identity_conflict = bool(
            show
            and show.type == content_match.type
            and show.tmdb_id
            and content_match.tmdb_id
            and show.tmdb_id != content_match.tmdb_id
        )
        content_identity_conflict = imdb_identity_conflict or tmdb_identity_conflict
        if not content_identity_conflict:
            if show and show.id != content_match.id:
                merge_show_records(
                    content_match.id,
                    show.id,
                    preferred_imdb_id=found_imdb_id,
                )
            show = content_match
            target_tmdb_id = show.tmdb_id or target_tmdb_id

    tmdb_match = (
        Show.objects.filter(tmdb_id=target_tmdb_id, type=resolved_type).first()
        if target_tmdb_id
        else None
    )
    if tmdb_match and not show:
        show = tmdb_match
    elif tmdb_match and show and tmdb_match.id != show.id:
        imdb_ids = {value for value in (tmdb_match.imdb_id, show.imdb_id) if value}
        imdb_identity_is_confirmed = (
            len(imdb_ids) <= 1 or (found_imdb_id and found_imdb_id in imdb_ids)
        )
        if imdb_identity_is_confirmed:
            if show.kinopub_id and not tmdb_match.kinopub_id:
                canonical_id, duplicate_id = show.id, tmdb_match.id
            else:
                canonical_id, duplicate_id = tmdb_match.id, show.id
            canonical_show = Show.objects.get(pk=canonical_id)
            duplicate_show = Show.objects.get(pk=duplicate_id)
            has_tmdb_conflict = (
                canonical_show.tmdb_id not in (None, '')
                and duplicate_show.tmdb_id not in (None, '')
                and canonical_show.tmdb_id != duplicate_show.tmdb_id
            )
            merge_show_records(
                canonical_id,
                duplicate_id,
                allow_tmdb_conflict=has_tmdb_conflict,
                preferred_imdb_id=found_imdb_id,
            )
            show = Show.objects.get(pk=canonical_id)
            target_tmdb_id = show.tmdb_id or target_tmdb_id
        else:
            logger.warning(
                'TMDB ID %s already belongs to show_id=%s with a conflicting IMDb ID; '
                'enriching show_id=%s without assigning that TMDB ID.',
                target_tmdb_id,
                tmdb_match.id,
                show.id,
            )
            target_tmdb_id = show.tmdb_id

    if not show:
        show = Show()

    show.tmdb_id = target_tmdb_id
    if found_imdb_id and not content_identity_conflict:
        if not Show.objects.filter(imdb_id=found_imdb_id).exclude(id=show.id).exists():
            show.imdb_id = found_imdb_id
            if not show.imdb_url:
                show.imdb_url = f'https://www.imdb.com/title/{found_imdb_id}/'

    if raw_title:
        show.title = raw_title

    if raw_orig_title:
        show.original_title = raw_orig_title

    date_str = details.get('release_date') or details.get('first_air_date')
    if date_str and len(date_str) >= 4 and date_str[:4].isdigit():
        show.year = int(date_str[:4])

    if overview:
        show.plot = overview

    poster_path = details.get('poster_path')
    if poster_path:
        show.tmdb_poster_path = poster_path

    status_str = details.get('status')
    if status_str:
        show.status = TMDB_STATUS_MAPPING.get(status_str, status_str)

    # TMDB's endpoint is authoritative for the media kind. Do not preserve a
    # stale value from an earlier dump import (movie IDs can be misclassified
    # as TV when the two daily dumps are processed independently).
    show.type = resolved_type

    show.save()
    if media_type == 'tv' and show.pk:
        SeriesTmdbLink.objects.filter(show_id=show.pk, tmdb_id=show.tmdb_id).delete()

    for g_data in details.get('genres', []):
        g_name = g_data.get('name')
        if g_name:
            genre_obj, _ = Genre.objects.get_or_create(name=g_name)
            show.genres.add(genre_obj)

    for c_data in details.get('production_countries', []):
        c_name = c_data.get('name')
        if c_name:
            c_name = normalize_country_name(c_name)
            country_obj, _ = Country.objects.get_or_create(name=c_name)
            show.countries.add(country_obj)

    credits_data = details.get('credits', {})
    cast_data = credits_data.get('cast', [])
    crew_data = credits_data.get('crew', [])
    if details.get('id') == show.tmdb_id:
        record_tmdb_director_evidence(show, media_type, credits_data.get('crew'))

    for person_data in cast_data[:30]:
        p_tmdb_id = person_data.get('id')
        p_name = person_data.get('name')
        if not p_name or is_excluded_tmdb_credit(
            media_type, details.get('id') or target_tmdb_id, p_tmdb_id, 'cast'
        ):
            continue

        person = find_person_for_tmdb(
            name=p_name,
            en_name=person_data.get('original_name'),
            tmdb_id=p_tmdb_id,
            show=show,
        )
        if not person:
            # Names are not identities.  Create a row when the TMDB-aware
            # matcher cannot find an unambiguous existing person.
            person = Person.objects.create(name=p_name)

        person = _save_tmdb_person(person, person_data)

        character = person_data.get('character') or 'Актёр'
        ShowCrew.objects.get_or_create(
            show=show,
            person=person,
            profession=character,
            defaults={'en_profession': 'Actor'},
        )

    for person_data in crew_data:
        job = person_data.get('job')
        if job not in ['Director', 'Producer', 'Writer', 'Executive Producer']:
            continue

        p_tmdb_id = person_data.get('id')
        p_name = person_data.get('name')
        if not p_name or is_excluded_tmdb_credit(
            media_type, details.get('id') or target_tmdb_id, p_tmdb_id, 'crew'
        ):
            continue

        person = find_person_for_tmdb(
            name=p_name,
            en_name=person_data.get('original_name'),
            tmdb_id=p_tmdb_id,
            show=show,
        )
        if not person:
            # Names are not identities.  Create a row when the TMDB-aware
            # matcher cannot find an unambiguous existing person.
            person = Person.objects.create(name=p_name)

        person = _save_tmdb_person(person, person_data)

        ShowCrew.objects.get_or_create(
            show=show,
            person=person,
            profession=job,
            defaults={'en_profession': person_data.get('department')},
        )

    if details.get('id') == show.tmdb_id:
        from app.services.director_credit_dedup import reconcile_sourceless_director_credits

        reconcile_sourceless_director_credits(show, crew_data)

    if media_type == 'movie':
        runtime = details.get('runtime')
        if runtime and runtime > 0:
            upsert_show_duration(
                show=show,
                season_number=None,
                episode_number=None,
                duration_seconds=runtime * 60,
                is_estimated=True,
                preserve_exact=True,
            )

    return show

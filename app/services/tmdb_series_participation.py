from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Lock, local
from uuid import uuid4

from django.core.cache import cache
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from app.models import SeriesParticipation, SeriesParticipationScan, Show, ShowCrew
from app.services.series_participation import replace_series_participation, store_tmdb_series_participation
from app.services.tmdb_client import SafeTMDBRequestError, TMDBClient, create_tmdb_session
from shared.constants import SERIES_TYPES

_FETCH_FAILED = object()


def sync_tmdb_series_participation(limit=200, workers=16):
    lock = 'tmdb_series_participation_lock'
    token = uuid4().hex
    if not cache.add(lock, token, timeout=7200):
        return {'busy': True}
    sessions, state, session_lock = [], local(), Lock()
    try:
        scans = SeriesParticipationScan.objects.filter(
            show_id=OuterRef('pk'), source='tmdb', fetched_at__gt=timezone.now() - timedelta(days=30)
        )
        shows = list(
            Show.objects.filter(Q(tmdb_id__isnull=False) | Q(series_tmdb_link__title_verified=True),
                                type__in=SERIES_TYPES)
            .filter(Exists(ShowCrew.objects.filter(show_id=OuterRef('pk'))))
            .filter(~Exists(scans)).select_related('series_tmdb_link').order_by('pk')[:limit]
        )

        def external_id(show):
            return show.tmdb_id or show.series_tmdb_link.tmdb_id

        ids = {external_id(show) for show in shows}
        existing = {}
        recent = SeriesParticipationScan.objects.filter(source='tmdb', fetched_at__gt=timezone.now() - timedelta(days=30))
        recent = recent.filter(Q(show__tmdb_id__in=ids) | Q(show__series_tmdb_link__tmdb_id__in=ids))
        for sid, tm, linked, available in recent.order_by('-available', '-fetched_at').values_list(
            'show_id', 'show__tmdb_id', 'show__series_tmdb_link__tmdb_id', 'available'
        ):
            existing.setdefault(tm or linked, (sid, available))

        def fetch(tmdb_id):
            if not hasattr(state, 'client'):
                session = create_tmdb_session()
                with session_lock:
                    sessions.append(session)
                state.client = TMDBClient(session=session)
            try:
                return tmdb_id, state.client.get_series_aggregate_credits(tmdb_id)
            except SafeTMDBRequestError:
                return tmdb_id, _FETCH_FAILED

        stored = unavailable = errors = 0
        with ThreadPoolExecutor(max_workers=workers) as executor:
            payloads = dict(executor.map(fetch, ids - existing.keys()))
            for show in shows:
                tmdb_id = external_id(show)
                if tmdb_id in existing:
                    sid, available = existing[tmdb_id]
                    if available:
                        entries = list(SeriesParticipation.objects.filter(show_id=sid, source='tmdb')
                                       .values_list('person_id', 'role', 'episode_count'))
                        replace_series_participation(show, 'tmdb', entries)
                        stored += 1
                    else:
                        SeriesParticipationScan.objects.update_or_create(
                            show=show, source='tmdb', defaults={'available': False}
                        )
                        unavailable += 1
                    continue
                payload = payloads[tmdb_id]
                if payload is _FETCH_FAILED:
                    errors += 1
                elif payload is None:
                    SeriesParticipationScan.objects.update_or_create(
                        show=show, source='tmdb', defaults={'available': False}
                    )
                    unavailable += 1
                elif store_tmdb_series_participation(show, payload):
                    stored += 1
                else:
                    SeriesParticipationScan.objects.update_or_create(
                        show=show, source='tmdb', defaults={'available': False}
                    )
                    unavailable += 1
        return {'stored': stored, 'unavailable': unavailable, 'errors': errors}
    finally:
        for session in sessions:
            session.close()
        if cache.get(lock) == token:
            cache.delete(lock)

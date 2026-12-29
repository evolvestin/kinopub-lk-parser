from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Lock, local
from uuid import uuid4

from django.core.cache import cache
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from app.models import SeriesParticipation, SeriesParticipationScan, Show, ShowCrew
from app.services.series_participation import replace_series_participation, store_tmdb_series_participation, tmdb_credit_fingerprint
from app.services.tmdb_episode_crew import ambiguous_crew_bounds
from app.services.tmdb_incremental_crew import refresh_episode_evidence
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
        any_scan = SeriesParticipationScan.objects.filter(show_id=OuterRef('pk'), source='tmdb')
        pending = SeriesParticipationScan.objects.filter(
            show_id=OuterRef('pk'), source='tmdb_episode', episode_data__pending=True
        )
        shows = list(
            Show.objects.filter(Q(tmdb_id__isnull=False) | Q(series_tmdb_link__title_verified=True),
                                type__in=SERIES_TYPES)
            .filter(Exists(ShowCrew.objects.filter(show_id=OuterRef('pk'))))
            .filter(Exists(pending) | (~Exists(scans) & (~Q(status='Finished') | ~Exists(any_scan))))
            .select_related('series_tmdb_link')
            .only('id', 'tmdb_id', 'series_tmdb_link__tmdb_id')
            .order_by('pk')[:limit]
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
        episode_client = None
        with ThreadPoolExecutor(max_workers=workers) as executor:
            payloads = dict(executor.map(fetch, ids - existing.keys()))
            for show in shows:
                tmdb_id = external_id(show)
                if tmdb_id in existing:
                    sid, available = existing[tmdb_id]
                    if available:
                        entries = list(SeriesParticipation.objects.filter(show_id=sid, source='tmdb')
                                       .values_list('person_id', 'role', 'episode_count'))
                        source_scan = SeriesParticipationScan.objects.get(show_id=sid, source='tmdb')
                        with transaction.atomic():
                            Show.objects.select_for_update().only('pk').get(pk=show.pk)
                            current = set(SeriesParticipation.objects.filter(show=show, source='tmdb')
                                          .values_list('person_id', 'role', 'episode_count'))
                            if current != set(entries):
                                replace_series_participation(show, 'tmdb', entries)
                            if not SeriesParticipationScan.objects.filter(show=show, source='tmdb_episode').exists():
                                derived = SeriesParticipationScan.objects.filter(
                                    show_id=sid, source='tmdb_episode'
                                ).first()
                                if derived:
                                    rows = SeriesParticipation.objects.filter(show_id=sid, source='tmdb_episode')
                                    replace_series_participation(show, 'tmdb_episode',
                                        list(rows.values_list('person_id', 'role', 'episode_count')))
                                    SeriesParticipationScan.objects.filter(show=show, source='tmdb_episode').update(
                                        available=derived.available, episode_data=derived.episode_data
                                    )
                            SeriesParticipationScan.objects.update_or_create(
                                show=show, source='tmdb',
                                defaults={'available': True, 'fingerprint': source_scan.fingerprint},
                            )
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
                else:
                    old_episode = SeriesParticipationScan.objects.filter(show=show, source='tmdb_episode').first()
                    old_data = old_episode.episode_data if old_episode else {}
                    if not store_tmdb_series_participation(show, payload):
                        SeriesParticipationScan.objects.update_or_create(
                            show=show, source='tmdb', defaults={'available': False}
                        )
                        unavailable += 1
                        continue
                    stored += 1
                    retained = old_episode and not old_data.get('pending') and SeriesParticipationScan.objects.filter(
                        show=show, source='tmdb_episode'
                    ).exists()
                    if not ambiguous_crew_bounds(payload) or retained:
                        continue
                    if episode_client is None:
                        session = create_tmdb_session()
                        sessions.append(session)
                        episode_client = TMDBClient(session=session)
                    try:
                        entries, evidence = refresh_episode_evidence(episode_client, tmdb_id, payload, old_data)
                    except SafeTMDBRequestError:
                        errors += 1
                        with transaction.atomic():
                            Show.objects.select_for_update().only('pk').get(pk=show.pk)
                            current = SeriesParticipationScan.objects.filter(show=show, source='tmdb').first()
                            if current and current.fingerprint == tmdb_credit_fingerprint(payload):
                                SeriesParticipationScan.objects.update_or_create(
                                    show=show, source='tmdb_episode',
                                    defaults={'available': False, 'episode_data': {**old_data, 'pending': True}},
                                )
                        continue
                    from app.models import Person
                    people = dict(Person.objects.filter(tmdb_id__in=[pid for pid, _, _ in entries or []])
                                      .values_list('tmdb_id', 'pk'))
                    with transaction.atomic():
                        Show.objects.select_for_update().only('pk').get(pk=show.pk)
                        current = SeriesParticipationScan.objects.filter(show=show, source='tmdb').first()
                        if not current or current.fingerprint != tmdb_credit_fingerprint(payload):
                            continue
                        replace_series_participation(show, 'tmdb_episode', [
                            (people[pid], role, n) for pid, role, n in entries or [] if pid in people
                        ])
                        SeriesParticipationScan.objects.filter(show=show, source='tmdb_episode').update(
                            episode_data=evidence, available=entries is not None
                        )
        return {'stored': stored, 'unavailable': unavailable, 'errors': errors}
    finally:
        for session in sessions:
            session.close()
        if cache.get(lock) == token:
            cache.delete(lock)

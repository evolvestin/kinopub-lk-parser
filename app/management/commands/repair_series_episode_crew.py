from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, local

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from app.models import Person, SeriesParticipation, SeriesParticipationScan, Show
from app.services.series_participation import replace_series_participation
from app.services.tmdb_client import SafeTMDBRequestError, TMDBClient, create_tmdb_session
from app.services.tmdb_episode_crew import fetch_episode_crew
from shared.constants import SERIES_TYPES


def repair_batch(limit=10, apply=False, workers=1):
    unknown = SeriesParticipation.objects.filter(
        show_id=OuterRef('pk'), source='tmdb', episode_count__isnull=True
    ).exclude(role='actor')
    recent = SeriesParticipationScan.objects.filter(
        show_id=OuterRef('pk'), source='tmdb_episode', fetched_at__gt=timezone.now() - timedelta(days=30)
    )
    shows = list(Show.objects.filter(type__in=SERIES_TYPES)
                 .filter(Q(tmdb_id__isnull=False) | Q(series_tmdb_link__title_verified=True))
                 .filter(Exists(unknown)).filter(~Exists(recent))
                 .select_related('series_tmdb_link').order_by('pk')[:limit])
    base_times = dict(SeriesParticipationScan.objects.filter(
        show_id__in=[s.pk for s in shows], source='tmdb'
    ).values_list('show_id', 'fetched_at'))
    state, lock, sessions = local(), Lock(), []
    resolved = incomplete = errors = stale = 0
    def fetch(show):
        if not hasattr(state, 'client'):
            session = create_tmdb_session()
            with lock:
                sessions.append(session)
            state.client = TMDBClient(session=session)
        try:
            return fetch_episode_crew(state.client, show.tmdb_id or show.series_tmdb_link.tmdb_id), False
        except SafeTMDBRequestError:
            return None, True

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(fetch, shows))
    finally:
        for session in sessions:
            session.close()
    for show, (entries, failed) in zip(shows, results):
        if failed:
            errors += 1
            continue
        if not apply:
            resolved += len(entries or [])
            incomplete += entries is None
            continue
        ids = dict(Person.objects.filter(tmdb_id__in=[pid for pid, _, _ in entries or []])
                   .values_list('tmdb_id', 'pk'))
        with transaction.atomic():
            Show.objects.select_for_update().only('pk').get(pk=show.pk)
            current = SeriesParticipationScan.objects.filter(show=show, source='tmdb').values_list(
                'fetched_at', flat=True
            ).first()
            if current != base_times.get(show.pk):
                stale += 1
                continue
            replace_series_participation(show, 'tmdb_episode', [
                (ids[pid], role, count) for pid, role, count in entries or [] if pid in ids
            ])
            SeriesParticipationScan.objects.filter(show=show, source='tmdb_episode').update(
                available=entries is not None
            )
            resolved += len(entries or [])
            incomplete += entries is None
    return {'checked': len(shows), 'resolved': resolved, 'incomplete': incomplete, 'errors': errors, 'stale': stale}


class Command(BaseCommand):
    help = 'Resolve ambiguous TMDB crew counts using complete season episode credits.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=10)
        parser.add_argument('--workers', type=int, default=1)
        parser.add_argument('--all', action='store_true')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        if options['limit'] < 1 or not 1 <= options['workers'] <= 16:
            raise CommandError('Invalid limit or worker count')
        if options['all'] and not options['apply']:
            raise CommandError('--all requires --apply')
        while True:
            result = repair_batch(options['limit'], options['apply'], options['workers'])
            self.stdout.write(str(result))
            self.stdout.flush()
            if result['errors']:
                raise CommandError('TMDB requests failed; retry to resume')
            if not options['all'] or not result['checked']:
                break

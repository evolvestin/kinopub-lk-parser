import re
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, local

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef, Q

from app.models import SeriesTmdbLink, Show, ShowCrew
from app.services.tmdb_client import SafeTMDBRequestError, TMDBClient, create_tmdb_session
from shared.constants import SERIES_TYPES


def title_imdb_id(show):
    for value in (show.imdb_id, show.imdb_url):
        match = re.search(r'(?:^|/)(tt\d{7,10})(?:$|[/?#])', value or '')
        if match:
            return match.group(1)
    return None


class Command(BaseCommand):
    help = 'Resolve remaining series using TMDB title lookup. Never uses person IMDb IDs.'

    def add_arguments(self, parser):
        parser.add_argument('--after', type=int, default=0)
        parser.add_argument('--all', action='store_true')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        state, lock, sessions = local(), Lock(), []
        after, checked, linked = options['after'], 0, 0

        def fetch(imdb):
            if not hasattr(state, 'client'):
                session = create_tmdb_session()
                with lock:
                    sessions.append(session)
                state.client = TMDBClient(session=session)
            return imdb, state.client.find_tv_by_title_imdb_id(imdb)

        try:
            with ThreadPoolExecutor(max_workers=8) as executor:
                while True:
                    shows = list(Show.objects.filter(
                        pk__gt=after, tmdb_id__isnull=True, series_tmdb_link__isnull=True, type__in=SERIES_TYPES
                    ).filter(Exists(ShowCrew.objects.filter(show_id=OuterRef('pk'))))
                      .filter(Q(imdb_id__isnull=False) | Q(imdb_url__isnull=False))
                      .order_by('pk').only('id', 'imdb_id', 'imdb_url')[:200])
                    if not shows:
                        break
                    ids = {title_imdb_id(show) for show in shows} - {None}
                    try:
                        results = dict(executor.map(fetch, ids))
                    except SafeTMDBRequestError as exc:
                        raise CommandError(f'TMDB lookup failed after show {after}: {exc}') from None
                    links = []
                    for show in shows:
                        tmdb = results.get(title_imdb_id(show))
                        if tmdb:
                            links.append(SeriesTmdbLink(
                                show=show, tmdb_id=tmdb, evidence_url=f'https://www.themoviedb.org/tv/{tmdb}'
                            ))
                    if options['apply']:
                        SeriesTmdbLink.objects.bulk_create(links, ignore_conflicts=True)
                    checked += len(shows)
                    linked += len(links)
                    after = shows[-1].pk
                    self.stdout.write(f'checked={checked} matches={linked} next_after={after}')
                    self.stdout.flush()
                    if not options['all']:
                        break
        finally:
            for session in sessions:
                session.close()

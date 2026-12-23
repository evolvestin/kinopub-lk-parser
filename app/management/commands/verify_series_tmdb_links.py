import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, local

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from app.models import SeriesParticipation, SeriesParticipationScan, SeriesTmdbLink
from app.services.tmdb_client import SafeTMDBRequestError, TMDBClient, create_tmdb_session


def normalized_title(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', value or '').casefold().replace('ё', 'е') if c.isalnum())


def title_matches(show, details):
    if not details:
        return False
    local_names = {normalized_title(show.title), normalized_title(show.original_title)} - {''}
    remote_names = {normalized_title(details.get('name')), normalized_title(details.get('original_name'))} - {''}
    alternatives = (details.get('alternative_titles') or {}).get('results', [])
    remote_names.update(normalized_title(row.get('title')) for row in alternatives if isinstance(row, dict))
    date = details.get('first_air_date') or ''
    year = int(date[:4]) if re.match(r'^\d{4}', date) else None
    return bool(local_names & remote_names) and (not show.year or not year or abs(show.year - year) <= 1)


def verify_batch(size=100, workers=8):
    links = list(SeriesTmdbLink.objects.filter(title_checked_at__isnull=True)
                 .select_related('show').order_by('pk')[:size])
    state, lock, sessions = local(), Lock(), []

    def fetch(tmdb):
        if not hasattr(state, 'client'):
            session = create_tmdb_session()
            with lock:
                sessions.append(session)
            state.client = TMDBClient(session=session)
        return tmdb, state.client.get_details(tmdb, 'tv')

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            details = dict(executor.map(fetch, {link.tmdb_id for link in links}))
        verified = review = 0
        with transaction.atomic():
            for link in links:
                link.title_checked_at = timezone.now()
                if title_matches(link.show, details[link.tmdb_id]):
                    link.title_verified = True
                    verified += 1
                else:
                    SeriesParticipation.objects.filter(show_id=link.show_id, source='tmdb').delete()
                    SeriesParticipationScan.objects.filter(show_id=link.show_id, source='tmdb').delete()
                    review += 1
            SeriesTmdbLink.objects.bulk_update(links, ['title_verified', 'title_checked_at'])
        return verified, review, len(links)
    finally:
        for session in sessions:
            session.close()


class Command(BaseCommand):
    help = 'Verify linked series by title and year before using TMDB credits.'

    def add_arguments(self, parser):
        parser.add_argument('--all', action='store_true')
        parser.add_argument('--workers', type=int, default=8)

    def handle(self, *args, **options):
        if not 1 <= options['workers'] <= 16:
            raise CommandError('Workers must be between 1 and 16')
        verified = review = 0
        while True:
            try:
                good, uncertain, checked = verify_batch(100, options['workers'])
            except SafeTMDBRequestError as exc:
                raise CommandError(f'TMDB verification failed: {exc}') from None
            verified += good
            review += uncertain
            self.stdout.write(f'verified={verified} review={review}')
            self.stdout.flush()
            if not options['all'] or not checked:
                break

from concurrent.futures import ThreadPoolExecutor
from threading import Lock, local

from django.core.management.base import BaseCommand
from django.utils import timezone

from app.management.commands.verify_series_tmdb_links import title_matches
from app.models import SeriesTmdbLink
from app.services.tmdb_client import TMDBClient, create_tmdb_session


class Command(BaseCommand):
    help = 'Review unverified series links against TMDB alternative titles.'

    def handle(self, *args, **options):
        state, lock, sessions = local(), Lock(), []

        def fetch(tmdb):
            if not hasattr(state, 'client'):
                session = create_tmdb_session()
                with lock:
                    sessions.append(session)
                state.client = TMDBClient(session=session)
            return tmdb, state.client.get_series_title_evidence(tmdb)

        after = verified = review = 0
        try:
            with ThreadPoolExecutor(max_workers=8) as executor:
                while True:
                    links = list(SeriesTmdbLink.objects.filter(
                        pk__gt=after, title_verified=False, title_checked_at__isnull=False
                    ).select_related('show').order_by('pk')[:100])
                    if not links:
                        break
                    details = dict(executor.map(fetch, {link.tmdb_id for link in links}))
                    good = []
                    for link in links:
                        if title_matches(link.show, details[link.tmdb_id]):
                            link.title_verified = True
                            link.title_checked_at = timezone.now()
                            good.append(link)
                    SeriesTmdbLink.objects.bulk_update(good, ['title_verified', 'title_checked_at'])
                    verified += len(good)
                    review += len(links) - len(good)
                    after = links[-1].pk
                    self.stdout.write(f'verified={verified} review={review}')
                    self.stdout.flush()
        finally:
            for session in sessions:
                session.close()

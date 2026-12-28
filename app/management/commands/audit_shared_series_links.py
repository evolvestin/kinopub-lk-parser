"""Recheck verified series links that collide with a direct TMDB identity."""
from django.core.management.base import BaseCommand
import time

from django.db.models import Subquery
from django.utils import timezone

from app.management.commands.verify_series_tmdb_links import title_matches
from app.models import SeriesTmdbLink, Show
from app.services.tmdb_client import TMDBClient, safe_tmdb_error
from shared.constants import SERIES_TYPES


class Command(BaseCommand):
    help = 'Recheck conflicting verified series links against TMDB title evidence.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        client = TMDBClient()
        direct = Show.objects.filter(type__in=SERIES_TYPES, tmdb_id__isnull=False)
        totals = dict(checked=0, invalidated=0, unresolved=0, errors=0)
        links = SeriesTmdbLink.objects.filter(
            title_verified=True, show__type__in=SERIES_TYPES, show__tmdb_id__isnull=True,
            tmdb_id__in=Subquery(direct.values('tmdb_id')),
        ).select_related('show')
        for link in links.iterator():
            try:
                details = client.get_series_title_evidence(link.tmdb_id)
                if not isinstance(details, dict) or details.get('id') != link.tmdb_id:
                    totals['unresolved'] += 1
                    continue
                totals['checked'] += 1
                if any(title_matches(show, details) for show in direct.filter(tmdb_id=link.tmdb_id)) and not title_matches(link.show, details):
                    if options['apply']:
                        SeriesTmdbLink.objects.filter(pk=link.pk, title_verified=True).update(
                            title_verified=False, title_checked_at=timezone.now(),
                        )
                    totals['invalidated'] += 1
                else:
                    totals['unresolved'] += 1
            except Exception as error:
                totals['errors'] += 1
                self.stderr.write(f'TMDB verification failed: {safe_tmdb_error(error)}')
            finally:
                time.sleep(0.5)
        self.stdout.write(f'{totals} applied={options["apply"]}')

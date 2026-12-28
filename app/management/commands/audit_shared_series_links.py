"""Recheck verified series links that collide with a direct TMDB identity."""
from django.core.management.base import BaseCommand
import time

from django.db import transaction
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
        totals = dict(checked=0, invalidated=0, corrected=0, unresolved=0, errors=0)
        links = SeriesTmdbLink.objects.filter(
            title_verified=True, show__type__in=SERIES_TYPES, show__tmdb_id__isnull=True,
            tmdb_id__in=Subquery(direct.values('tmdb_id')),
        ).select_related('show')
        for link in links.iterator():
            try:
                details = client._get_catalog_json(
                    f'tv/{link.tmdb_id}', {'append_to_response': 'alternative_titles,external_ids'}
                )
                if not isinstance(details, dict) or details.get('id') != link.tmdb_id:
                    totals['unresolved'] += 1
                    continue
                totals['checked'] += 1
                owners = list(direct.filter(tmdb_id=link.tmdb_id))
                owner_matches = any(title_matches(show, details) for show in owners)
                linked_matches = title_matches(link.show, details)
                if owner_matches and not linked_matches:
                    if options['apply']:
                        SeriesTmdbLink.objects.filter(pk=link.pk, title_verified=True).update(
                            title_verified=False, title_checked_at=timezone.now(),
                        )
                    totals['invalidated'] += 1
                elif linked_matches and not owner_matches and len(owners) == 1:
                    imdb = (details.get('external_ids') or {}).get('imdb_id')
                    owner = owners[0]
                    if not imdb or link.show.imdb_id != imdb or owner.imdb_id == imdb:
                        totals['unresolved'] += 1
                        continue
                    if options['apply']:
                        with transaction.atomic():
                            locked = list(Show.objects.select_for_update().filter(
                                pk__in=[owner.pk, link.show_id]
                            ).order_by('pk'))
                            current = {show.pk: show for show in locked}
                            if (len(current) != 2 or current[owner.pk].tmdb_id != link.tmdb_id
                                    or current[link.show_id].tmdb_id is not None
                                    or current[link.show_id].imdb_id != imdb
                                    or current[owner.pk].imdb_id == imdb
                                    or not SeriesTmdbLink.objects.filter(pk=link.pk, title_verified=True).exists()):
                                totals['unresolved'] += 1
                                continue
                            Show.objects.filter(pk=owner.pk).update(tmdb_id=None)
                            Show.objects.filter(pk=link.show_id).update(tmdb_id=link.tmdb_id)
                    totals['corrected'] += 1
                else:
                    totals['unresolved'] += 1
            except Exception as error:
                totals['errors'] += 1
                self.stderr.write(f'TMDB verification failed: {safe_tmdb_error(error)}')
            finally:
                time.sleep(0.5)
        self.stdout.write(f'{totals} applied={options["apply"]}')

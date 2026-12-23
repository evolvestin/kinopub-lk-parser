from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import IntegrityError
from django.db.models import Count

from app.management.commands.link_series_tmdb_ids import kp_title_id
from app.models import SeriesTmdbLink, Show
from app.services.show_merge import ShowMergeConflictError, merge_show_records
from app.services.tmdb_client import TMDBClient, SafeTMDBRequestError
from shared.constants import SERIES_TYPES


def compatible(left, right):
    a, b = kp_title_id(left.kinopoisk_url), kp_title_id(right.kinopoisk_url)
    return not (a and b and a != b)


class Command(BaseCommand):
    help = 'Merge series with verified identical TMDB IDs. Dry run unless --apply.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--verify-title-conflicts', action='store_true')
        parser.add_argument('--limit', type=int, default=0)

    def handle(self, *args, **options):
        merged = skipped = 0
        client = TMDBClient()
        verified = {}

        def attempt(left, right):
            nonlocal merged, skipped
            if not compatible(left, right):
                self.stdout.write(f'skipped {left.pk} <- {right.pk}: conflicting Kinopoisk title IDs')
                skipped += 1
                return
            preferred = None
            if left.imdb_id and right.imdb_id and left.imdb_id != right.imdb_id:
                if not options['verify_title_conflicts']:
                    skipped += 1
                    return
                tmdb = left.tmdb_id or right.tmdb_id
                if not tmdb:
                    link = SeriesTmdbLink.objects.filter(show_id__in=[left.pk, right.pk]).first()
                    tmdb = link.tmdb_id if link else None
                if not tmdb:
                    skipped += 1
                    return
                if tmdb not in verified:
                    try:
                        details = client.get_details(tmdb, 'tv') or {}
                        verified[tmdb] = (details.get('external_ids') or {}).get('imdb_id')
                    except SafeTMDBRequestError:
                        verified[tmdb] = None
                preferred = verified[tmdb]
                if preferred not in (left.imdb_id, right.imdb_id):
                    self.stdout.write(f'skipped {left.pk} <- {right.pk}: TMDB did not confirm either title ID')
                    skipped += 1
                    return
            if options['apply']:
                try:
                    merge_show_records(left.pk, right.pk, allow_kinopub_alias=True, preferred_imdb_id=preferred)
                except (ShowMergeConflictError, IntegrityError) as exc:
                    self.stdout.write(f'skipped {left.pk} <- {right.pk}: {type(exc).__name__}: {str(exc)[:180]}')
                    skipped += 1
                    return
            merged += 1

        links = list(SeriesTmdbLink.objects.filter(show__type__in=SERIES_TYPES, title_verified=True)
                     .select_related('show').order_by('show_id'))
        for link in links:
            if options['limit'] and merged >= options['limit']:
                break
            if not Show.objects.filter(pk=link.show_id).exists():
                continue
            candidates = list(Show.objects.filter(tmdb_id=link.tmdb_id, type__in=SERIES_TYPES)
                              .exclude(pk=link.show_id))
            if len(candidates) != 1:
                if candidates:
                    self.stdout.write(f'skipped {link.show_id}: multiple direct TMDB matches')
                    skipped += 1
                continue
            linked, direct = link.show, candidates[0]
            if linked.kinopub_id or not direct.kinopub_id:
                attempt(linked, direct)
            else:
                attempt(direct, linked)

        groups = defaultdict(list)
        duplicate_ids = Show.objects.filter(tmdb_id__isnull=False, type__in=SERIES_TYPES).values(
            'tmdb_id'
        ).annotate(n=Count('id')).filter(n__gt=1).values('tmdb_id')
        for show in Show.objects.filter(tmdb_id__in=duplicate_ids, type__in=SERIES_TYPES).order_by('pk'):
            groups[show.tmdb_id].append(show)
        for group in groups.values():
            if options['limit'] and merged >= options['limit']:
                break
            if len(group) < 2:
                continue
            group.sort(key=lambda show: (not bool(show.kinopub_id), show.pk))
            canonical = group[0]
            for duplicate in group[1:]:
                attempt(canonical, duplicate)
        self.stdout.write(f'merges={merged} skipped={skipped} applied={options["apply"]}')

from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import IntegrityError
from app.management.commands.verify_series_tmdb_links import normalized_title

from app.management.commands.link_series_tmdb_ids import kp_title_id
from app.models import SeriesTmdbLink, Show
from app.services.show_merge import ShowMergeConflictError, merge_show_records
from app.services.tmdb_client import TMDBClient, SafeTMDBRequestError
from shared.constants import SERIES_TYPES


def compatible(left, right):
    a, b = kp_title_id(left.kinopoisk_url), kp_title_id(right.kinopoisk_url)
    return not (a and b and a != b)


def corroborated(left, right):
    """Require title evidence as well as the shared TMDB identity."""
    a, b = kp_title_id(left.kinopoisk_url), kp_title_id(right.kinopoisk_url)
    if a and a == b or left.imdb_id and left.imdb_id == right.imdb_id:
        return True
    names = lambda show: {normalized_title(show.title), normalized_title(show.original_title)} - {''}
    return bool(names(left) & names(right)) and (
        not left.year or not right.year or abs(left.year - right.year) <= 1
    )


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
            if not corroborated(left, right):
                self.stdout.write(f'skipped {left.pk} <- {right.pk}: title or year mismatch')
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

        # Include link-to-link matches as well as direct-to-link matches.
        groups = defaultdict(set)
        for pk, tmdb in Show.objects.filter(type__in=SERIES_TYPES, tmdb_id__isnull=False).values_list('pk', 'tmdb_id'):
            groups[tmdb].add(pk)
        for pk, tmdb, direct in SeriesTmdbLink.objects.filter(
            show__type__in=SERIES_TYPES, title_verified=True
        ).values_list('show_id', 'tmdb_id', 'show__tmdb_id'):
            if direct and direct != tmdb:
                skipped += 1
                continue
            groups[tmdb].add(pk)
        for group in groups.values():
            if options['limit'] and merged >= options['limit']:
                break
            if len(group) < 2:
                continue
            ordered = sorted(Show.objects.filter(pk__in=group), key=lambda show: (not bool(show.kinopub_id), show.pk))
            canonical = ordered[0]
            for duplicate in ordered[1:]:
                if options['limit'] and merged >= options['limit']:
                    break
                if not Show.objects.filter(pk=canonical.pk).exists() or not Show.objects.filter(pk=duplicate.pk).exists():
                    continue
                attempt(canonical, duplicate)
        self.stdout.write(f'merges={merged} skipped={skipped} applied={options["apply"]}')

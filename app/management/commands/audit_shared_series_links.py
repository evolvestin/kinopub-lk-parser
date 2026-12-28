"""Recheck verified series links that collide with a direct TMDB identity."""
from django.core.management.base import BaseCommand
import time

from django.db import transaction
from django.db.models import Count, Subquery
from django.utils import timezone

from app.management.commands.verify_series_tmdb_links import title_matches
from app.management.commands.merge_verified_series_duplicates import compatible
from app.models import SeriesTmdbLink, Show
from app.services.show_merge import ShowMergeConflictError, merge_show_records
from app.services.tmdb_client import TMDBClient, safe_tmdb_error
from shared.constants import SERIES_TYPES


def can_reassign_identity(owner, linked, details):
    """Require corroboration before moving a wrongly assigned direct identity."""
    imdb = (details.get('external_ids') or {}).get('imdb_id')
    if imdb and linked.imdb_id and linked.imdb_id != imdb:
        return False
    confirmed_imdb = bool(imdb and linked.imdb_id == imdb and owner.imdb_id != imdb)
    date = details.get('first_air_date') or ''
    remote_year = int(date[:4]) if date[:4].isdigit() else None
    distinct_year = bool(remote_year and owner.year and abs(owner.year - remote_year) > 1)
    return confirmed_imdb or distinct_year


def has_distinct_source_year(owner, details):
    date = details.get('first_air_date') or ''
    remote_year = int(date[:4]) if date[:4].isdigit() else None
    return bool(remote_year and owner.year and abs(owner.year - remote_year) > 1)


def confirmed_link_winner(links, details):
    imdb = (details.get('external_ids') or {}).get('imdb_id')
    if not imdb:
        return None
    matches = [link for link in links if link.show.imdb_id == imdb and title_matches(link.show, details)]
    return matches[0] if len(matches) == 1 else None


class Command(BaseCommand):
    help = 'Recheck conflicting verified series links against TMDB title evidence.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        client = TMDBClient()
        direct = Show.objects.filter(type__in=SERIES_TYPES, tmdb_id__isnull=False)
        totals = dict(checked=0, invalidated=0, corrected=0, merged=0, unresolved=0, errors=0)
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
                elif linked_matches and owner_matches and len(owners) == 1:
                    owner = owners[0]
                    preferred = (details.get('external_ids') or {}).get('imdb_id')
                    conflict = owner.imdb_id and link.show.imdb_id and owner.imdb_id != link.show.imdb_id
                    if not compatible(owner, link.show) or (conflict and preferred not in (owner.imdb_id, link.show.imdb_id)):
                        totals['unresolved'] += 1
                        continue
                    canonical, duplicate = sorted(
                        (owner, link.show), key=lambda s: (not bool(s.kinopub_id), s.pk)
                    )
                    if options['apply']:
                        try:
                            merge_show_records(canonical.pk, duplicate.pk, allow_kinopub_alias=True,
                                               preferred_imdb_id=preferred if conflict else None)
                        except ShowMergeConflictError:
                            totals['unresolved'] += 1
                            continue
                    totals['merged'] += 1
                elif linked_matches and not owner_matches and len(owners) == 1:
                    imdb = (details.get('external_ids') or {}).get('imdb_id')
                    owner = owners[0]
                    reassign = can_reassign_identity(owner, link.show, details)
                    clear_only = not reassign and has_distinct_source_year(owner, details)
                    if not reassign and not clear_only:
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
                                    or current[link.show_id].imdb_id != link.show.imdb_id
                                    or current[owner.pk].year != owner.year
                                    or current[owner.pk].title != owner.title
                                    or current[owner.pk].original_title != owner.original_title
                                    or current[link.show_id].title != link.show.title
                                    or current[link.show_id].original_title != link.show.original_title
                                    or current[link.show_id].year != link.show.year
                                    or not SeriesTmdbLink.objects.filter(pk=link.pk, title_verified=True).exists()):
                                totals['unresolved'] += 1
                                continue
                            Show.objects.filter(pk=owner.pk).update(tmdb_id=None)
                            if reassign:
                                Show.objects.filter(pk=link.show_id).update(tmdb_id=link.tmdb_id)
                    totals['corrected'] += 1
                else:
                    totals['unresolved'] += 1
            except Exception as error:
                totals['errors'] += 1
                self.stderr.write(f'TMDB verification failed: {safe_tmdb_error(error)}')
            finally:
                time.sleep(0.5)
        groups = SeriesTmdbLink.objects.filter(title_verified=True, show__type__in=SERIES_TYPES).values(
            'tmdb_id'
        ).annotate(n=Count('pk')).filter(n__gt=1).values_list('tmdb_id', flat=True)
        for tmdb_id in list(groups):
            try:
                details = client._get_catalog_json(
                    f'tv/{tmdb_id}', {'append_to_response': 'alternative_titles,external_ids'}
                )
                if not isinstance(details, dict) or details.get('id') != tmdb_id:
                    totals['unresolved'] += 1
                    continue
                links = list(SeriesTmdbLink.objects.filter(
                    tmdb_id=tmdb_id, title_verified=True, show__type__in=SERIES_TYPES
                ).select_related('show'))
                winner = confirmed_link_winner(links, details)
                if winner is None:
                    totals['unresolved'] += 1
                    continue
                others = [link.pk for link in links if link.pk != winner.pk]
                if options['apply']:
                    SeriesTmdbLink.objects.filter(pk__in=others, tmdb_id=tmdb_id, title_verified=True).update(
                        title_verified=False, title_checked_at=timezone.now()
                    )
                totals['invalidated'] += len(others)
            except Exception as error:
                totals['errors'] += 1
                self.stderr.write(f'TMDB verification failed: {safe_tmdb_error(error)}')
            finally:
                time.sleep(0.5)
        self.stdout.write(f'{totals} applied={options["apply"]}')

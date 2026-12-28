"""Repair only source-confirmed director conflicts."""
from django.core.management.base import BaseCommand
from django.db import connection, transaction

from app.models import Person, Show
from app.services.director_credit_dedup import reconcile_sourceless_director_credits
from app.services.health_metric_reviews import staged_director_counts
from app.services.tmdb_client import TMDBClient, safe_tmdb_error
from app.services.verified_person_merge import merge_person_aliases, validate_person_merge
from app.management.commands.verify_series_tmdb_links import normalized_title


def find_confirmed_movie_details(client, show, people):
    """Find a source title only with exact title, year and known director identity."""
    title = normalized_title(show.original_title)
    director_ids = {p.tmdb_id for p in people if p.tmdb_id}
    if not title or not show.year or not director_ids:
        return None
    results = client._get_catalog_json('search/movie', {'query': show.original_title, 'year': show.year}) or {}
    matches = [r for r in results.get('results', []) if normalized_title(r.get('original_title')) == title
               and (r.get('release_date') or '')[:4] == str(show.year)]
    if len(matches) != 1:
        return None
    details = client.get_details(matches[0]['id'], 'movie')
    crew = ((details or {}).get('credits') or {}).get('crew') or []
    return details if any(c.get('job') == 'Director' and c.get('id') in director_ids for c in crew) else None


class Command(BaseCommand):
    help = 'Check current director candidates against stored identities and exact TMDB title credits.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL jit=off")
            cursor.execute("SET LOCAL enable_parallel_hash=off")
            cursor.execute("SET LOCAL work_mem='128MB'")
            cursor.execute("SET LOCAL statement_timeout='900s'")
            rows = staged_director_counts(audit_rows=True)
        client = TMDBClient()
        totals = dict(groups=len(rows), merged=0, removed_credits=0, pending=0, errors=0)
        for show_id, name, ids in rows:
            people = list(Person.objects.filter(pk__in=ids, master_person__isnull=True).order_by('pk'))
            if len(people) != len(ids):
                totals['pending'] += 1
                continue
            merged = False
            if len(people) == 2:
                master, alias = sorted(people, key=lambda p: (not bool(p.tmdb_id), p.pk))
                try:
                    validate_person_merge(master, alias)
                    if options['apply']:
                        count, _ = merge_person_aliases(master.pk, [alias.pk])
                        totals['merged'] += count
                        merged = bool(count)
                    else:
                        totals['merged'] += 1
                    merged = True
                except ValueError:
                    pass
            if merged:
                continue
            show = Show.objects.get(pk=show_id)
            media = 'tv' if show.type in ('Series', 'Documentary Series', 'TV Show') else 'movie'
            if not client.api_key:
                totals['pending'] += 1
                continue
            try:
                data = (client.get_details(show.tmdb_id, media) if show.tmdb_id else
                        find_confirmed_movie_details(client, show, people) if media == 'movie' else None)
                if not isinstance(data, dict) or (show.tmdb_id and data.get('id') != show.tmdb_id):
                    totals['pending'] += 1
                    continue
                removed = 0
                if options['apply']:
                    removed = reconcile_sourceless_director_credits(
                        show, (data.get('credits') or {}).get('crew')
                    )
                    totals['removed_credits'] += removed
                totals['pending'] += int(not removed)
            except Exception as error:
                totals['errors'] += 1
                self.stderr.write(f'TMDB audit failed: {safe_tmdb_error(error)}')
        self.stdout.write(f'{totals} applied={options["apply"]}')

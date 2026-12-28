"""Check actionable role gaps against TMDB person credits."""
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from app.models import HealthMetricReview, Person, SeriesParticipation, SeriesTmdbLink, Show, ShowCrew
from app.services.credit_roles import credit_role
from app.services.health_metric_reviews import person_fingerprint, unused_review_counts
from app.services.tmdb_client import TMDBClient, safe_tmdb_error
from shared.constants import SERIES_TYPES


def catalog_credits(payload, person_id):
    if not isinstance(payload, dict) or payload.get('id') != person_id:
        raise ValueError('invalid person response')
    if not all(isinstance(payload.get(k), list) for k in ('cast', 'crew')):
        raise ValueError('invalid credits response')
    rows = []
    for kind in ('cast', 'crew'):
        for item in payload[kind]:
            if not isinstance(item, dict) or not isinstance(item.get('id'), int):
                raise ValueError('invalid credit')
            media = item.get('media_type')
            job = 'Actor' if kind == 'cast' else item.get('job')
            if media not in ('movie', 'tv') or not isinstance(job, str) or not job.strip():
                continue
            if media == 'movie' and kind == 'crew' and job not in (
                'Director', 'Producer', 'Writer', 'Executive Producer'
            ):
                continue
            rows.append((media, item['id'], kind, job, item))
    return rows


def matching_shows(rows):
    movie_ids = {tid for media, tid, *_ in rows if media == 'movie'}
    tv_ids = {tid for media, tid, *_ in rows if media == 'tv'}
    movies = {}
    for show in Show.objects.filter(tmdb_id__in=movie_ids, type__in=(
        'Movie', 'Documentary Movie', '3D Movie', 'Concert'
    )):
        movies.setdefault(show.tmdb_id, []).append(show)
    series = {}
    for show in Show.objects.filter(tmdb_id__in=tv_ids, type__in=SERIES_TYPES):
        series.setdefault(show.tmdb_id, {})[show.pk] = show
    for link in SeriesTmdbLink.objects.filter(tmdb_id__in=tv_ids, title_verified=True).select_related('show'):
        if link.show.type in SERIES_TYPES and link.show.tmdb_id in (None, link.tmdb_id):
            series.setdefault(link.tmdb_id, {})[link.show_id] = link.show
    return movies, series


@transaction.atomic
def apply_credits(person, rows, movies, series):
    """Use exact title IDs. TV credits never expand the show-card crew."""
    written = 0
    pending = False
    for media, tid, kind, job, item in rows:
        matches = movies.get(tid, []) if media == 'movie' else list(series.get(tid, {}).values())
        if len(matches) > 1:
            pending = True
            continue
        if not matches:
            continue
        show = matches[0]
        if media == 'movie':
            profession = (item.get('character') or 'Actor') if kind == 'cast' else job
            _, created = ShowCrew.objects.get_or_create(
                show=show, person=person, profession=profession,
                defaults={'canonical_person_id': person.master_person_id or person.pk,
                          'en_profession': 'Actor' if kind == 'cast' else job},
            )
        else:
            role = credit_role('Actor' if kind == 'cast' else job)
            if not role:
                pending = True
                continue
            count = item.get('episode_count')
            if type(count) is not int or count < 0:
                count = None
            _, created = SeriesParticipation.objects.get_or_create(
                show=show, person=person, role=role, source='tmdb',
                defaults={'episode_count': count},
            )
        written += int(created)
    return written, pending


class Command(BaseCommand):
    help = 'Audit role gaps using exact TMDB person and title IDs. Rate limited, no KinoPub requests.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        client = TMDBClient()
        if not client.api_key:
            raise CommandError('TMDB is not configured')
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL jit=off")
            cursor.execute("SET LOCAL enable_parallel_hash=off")
            cursor.execute("SET LOCAL work_mem='128MB'")
            cursor.execute("SET LOCAL statement_timeout='900s'")
            ids = unused_review_counts(audit_ids=True)
        totals = dict(checked=0, credits=0, reviewed=0, pending=0, errors=0)
        for person in Person.objects.filter(pk__in=ids, master_person__isnull=True).iterator():
            if not person.tmdb_id:
                totals['pending'] += 1
                continue
            try:
                payload = client._get_catalog_json(f'person/{person.tmdb_id}/combined_credits')
                rows = catalog_credits(payload, person.tmdb_id)
                movies, series = matching_shows(rows)
            except Exception as error:
                totals['errors'] += 1
                self.stderr.write(f'TMDB audit failed: {safe_tmdb_error(error)}')
                time.sleep(0.5)
                continue
            totals['checked'] += 1
            has_match = any((movies.get(tid) if media == 'movie' else series.get(tid))
                            for media, tid, *_ in rows)
            if options['apply'] and has_match:
                written, pending = apply_credits(person, rows, movies, series)
                totals['credits'] += written
                totals['pending'] += int(pending)
            elif not has_match:
                if options['apply']:
                    fp = Person.objects.filter(pk=person.pk).annotate(fp=person_fingerprint()).values_list('fp', flat=True).get()
                    HealthMetricReview.objects.update_or_create(
                        kind='unused_person', subject=str(person.pk),
                        defaults={'fingerprint': fp, 'reason': 'tmdb_no_eligible_catalog_credit',
                                  'reviewed_at': timezone.now()},
                    )
                totals['reviewed'] += 1
            else:
                totals['pending'] += 1
            time.sleep(0.5)
        self.stdout.write(f'{totals} applied={options["apply"]}')

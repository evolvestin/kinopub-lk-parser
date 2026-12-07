from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
from threading import Lock, local
import time

import requests
from celery.exceptions import SoftTimeLimitExceeded
from django import db
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from app.management.base import LoggableBaseCommand
from app.models import Show, ShowCrew
from app.services.tmdb_client import TMDBClient, create_tmdb_session, sync_show_from_tmdb

logger = logging.getLogger(__name__)
_tmdb_lookup_thread = local()
TMDB_REQUESTS_PER_SECOND = 15
# The candidate window is capped at 9,000 rows, so a 5,000-ID update keeps
# parameter counts bounded without issuing dozens of tiny UPDATE statements.
TMDB_MARKER_UPDATE_BATCH_SIZE = 5000


class _RequestPacer:
    def __init__(self, interval=None):
        self.interval = interval if interval is not None else 1 / TMDB_REQUESTS_PER_SECOND
        self.lock = Lock()
        self.next_request_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            delay = max(0.0, self.next_request_at - now)
            self.next_request_at = max(now, self.next_request_at) + self.interval
        if delay:
            time.sleep(delay)


class Command(LoggableBaseCommand):
    # TMDB calls are I/O-bound. Ten requests per second stays well below the
    # documented approximate ceiling and leaves room for other application
    # traffic; catalog writes stay serial.
    LOOKUP_WORKERS = 64
    LOOKUP_BATCH_SIZE = 250

    help = (
        'Enriches bare TMDB and IMDb-only shows with metadata, genres, countries, '
        'and crew.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit',
            type=int,
            default=9000,
            help='Maximum number of shows to enrich in one execution.',
        )

    def handle(self, *args, **options):
        limit = options.get('limit', 9000)
        logging.info(f'Starting TMDB enrichment task. Target limit: {limit}')

        genre_rows = Show.genres.through.objects.filter(show_id=OuterRef('pk'))
        country_rows = Show.countries.through.objects.filter(show_id=OuterRef('pk'))
        crew_rows = ShowCrew.objects.filter(show_id=OuterRef('pk'))
        candidate_fields = ('updated_at', 'id', 'tmdb_id', 'imdb_id', 'type')
        tmdb_check_fields = candidate_fields + (
            'plot',
            'year',
            'tmdb_poster_path',
            'has_genres',
            'has_countries',
            'has_crew',
        )
        tmdb_candidates = []
        complete_tmdb_ids = []
        if limit > 0:
            unchecked_tmdb_rows = list(
                Show.objects.filter(tmdb_enrichment_checked_at__isnull=True)
                .filter(tmdb_id__isnull=False)
                .annotate(
                    has_genres=Exists(genre_rows),
                    has_countries=Exists(country_rows),
                    has_crew=Exists(crew_rows),
                )
                .order_by('updated_at', 'id')
                .values_list(*tmdb_check_fields)[:limit]
            )
            for row in unchecked_tmdb_rows:
                updated_at, show_id, tmdb_id, imdb_id, show_type = row[:5]
                plot, year, poster_path, has_genres, has_countries, has_crew = row[5:]
                if (
                    plot
                    and year is not None
                    and poster_path
                    and has_genres
                    and has_countries
                    and has_crew
                ):
                    complete_tmdb_ids.append(show_id)
                else:
                    tmdb_candidates.append(
                        (updated_at, show_id, tmdb_id, imdb_id, show_type)
                    )
        if complete_tmdb_ids:
            marker_checked_at = timezone.now()
            for start in range(0, len(complete_tmdb_ids), TMDB_MARKER_UPDATE_BATCH_SIZE):
                Show.objects.filter(
                    id__in=complete_tmdb_ids[
                        start : start + TMDB_MARKER_UPDATE_BATCH_SIZE
                    ]
                ).update(tmdb_enrichment_checked_at=marker_checked_at)
            logger.info(
                'Marked %s complete TMDB shows checked in bounded ID batches.',
                len(complete_tmdb_ids),
            )
        remaining_limit = max(0, limit - len(tmdb_candidates))
        imdb_candidates = []
        if remaining_limit:
            imdb_candidates = list(
                Show.objects.filter(
                    tmdb_enrichment_checked_at__isnull=True,
                    tmdb_id__isnull=True,
                    imdb_id__isnull=False,
                    kinopub_id__isnull=True,
                )
                .exclude(imdb_id='')
                .order_by('updated_at', 'id')
                .values_list(*candidate_fields)[:remaining_limit]
            )
        candidates = [
            (show_id, tmdb_id, imdb_id, show_type)
            for _, show_id, tmdb_id, imdb_id, show_type in (
                tmdb_candidates + imdb_candidates
            )
        ]

        if not candidates:
            logging.info('No shows found requiring TMDB enrichment.')
            return

        processed_count = 0
        success_count = 0
        no_data_count = 0
        imdb_only_count = sum(tmdb_id is None for _, tmdb_id, _, _ in candidates)
        logging.info(
            'Selected %s TMDB enrichment candidates, including %s IMDb-only shows.',
            len(candidates),
            imdb_only_count,
        )
        consecutive_errors = 0
        error_threshold = 10
        request_pacer = _RequestPacer()

        try:
            with ThreadPoolExecutor(max_workers=self.LOOKUP_WORKERS) as lookup_executor:
                for batch_start in range(0, len(candidates), self.LOOKUP_BATCH_SIZE):
                    batch = candidates[batch_start : batch_start + self.LOOKUP_BATCH_SIZE]
                    lookup_results = self._prefetch_imdb_lookups(
                        batch, lookup_executor, request_pacer
                    )
                    details_results = self._prefetch_tmdb_details(
                        batch, lookup_results, lookup_executor, request_pacer
                    )

                    # Only external lookups are concurrent. Apply every catalog
                    # mutation in the existing serial order while the task holds
                    # the shared catalog and rating locks.
                    for show_id, tmdb_id, imdb_id, show_type in batch:
                        try:
                            media_type = (
                                'tv'
                                if show_type in ('Series', 'Documentary Series', 'TV Show')
                                else 'movie'
                            )
                            sync_kwargs = {
                                'show_id': show_id,
                                'tmdb_id': tmdb_id,
                                'imdb_id': imdb_id,
                                'media_type': media_type,
                            }
                            if show_id in lookup_results:
                                lookup_result = lookup_results[show_id]
                                if isinstance(lookup_result, Exception):
                                    raise lookup_result
                                sync_kwargs.update(
                                    imdb_lookup_result=lookup_result,
                                    imdb_lookup_performed=True,
                                )
                            if show_id in details_results:
                                details_result = details_results[show_id]
                                if isinstance(details_result, Exception):
                                    raise details_result
                                sync_kwargs.update(
                                    tmdb_details=details_result,
                                    tmdb_details_performed=True,
                                )
                            updated_show = sync_show_from_tmdb(**sync_kwargs)

                            if updated_show:
                                success_count += 1
                            else:
                                no_data_count += 1
                                Show.objects.filter(id=show_id).update(updated_at=timezone.now())

                            checked_show_id = updated_show.id if updated_show else show_id

                            # A successful TMDB request is terminal for this enrichment pass:
                            # fields absent from the response are genuine missing data and must
                            # not cause the same show to be selected on every hourly run.
                            Show.objects.filter(id=checked_show_id).update(
                                tmdb_enrichment_checked_at=timezone.now()
                            )

                            processed_count += 1
                            consecutive_errors = 0

                        except SoftTimeLimitExceeded:
                            raise
                        except requests.RequestException as e:
                            consecutive_errors += 1
                            logging.warning(
                                f'TMDB API request failed for show_id={show_id} '
                                f'(tmdb_id={tmdb_id}): {e}'
                            )
                            if getattr(e.response, 'status_code', None) == 429:
                                time.sleep(3)

                            if consecutive_errors >= error_threshold:
                                logging.error(
                                    'Aborting TMDB enrichment: Too many consecutive network errors.'
                                )
                                break
                        except Exception as e:
                            processed_count += 1
                            logging.error(f'Error enriching show_id={show_id}: {e}', exc_info=True)

                        if processed_count and processed_count % 500 == 0:
                            logging.info(
                                f'Enrichment progress: {processed_count}/{len(candidates)} processed...'
                            )
                            db.reset_queries()

                    if consecutive_errors >= error_threshold:
                        break

        except SoftTimeLimitExceeded:
            logging.warning(
                'Soft time limit reached during TMDB enrichment. Saving progress and exiting.'
            )

        logging.info(
            f'TMDB enrichment completed. Processed: {processed_count}, '
            f'Successfully updated: {success_count}, No data from TMDB: {no_data_count}'
        )

    def _prefetch_imdb_lookups(self, candidates, executor, request_pacer):
        futures = {
            executor.submit(self._fetch_imdb_lookup, imdb_id, request_pacer): show_id
            for show_id, tmdb_id, imdb_id, _ in candidates
            if tmdb_id is None and imdb_id
        }
        results = {}
        for future in as_completed(futures):
            show_id = futures[future]
            try:
                results[show_id] = future.result()
            except Exception as exc:
                results[show_id] = exc
        return results

    def _prefetch_tmdb_details(self, candidates, lookup_results, executor, request_pacer):
        futures = {}
        for show_id, tmdb_id, imdb_id, show_type in candidates:
            if not tmdb_id:
                lookup_result = lookup_results.get(show_id)
                if isinstance(lookup_result, Exception):
                    continue
                found_data, detected_type = lookup_result or (None, None)
                tmdb_id = found_data.get('id') if found_data else None
                show_type = detected_type or show_type
            if not tmdb_id:
                continue

            media_type = (
                'tv'
                if show_type in ('Series', 'Documentary Series', 'TV Show')
                else 'movie'
            )
            futures[
                executor.submit(
                    self._fetch_tmdb_details,
                    tmdb_id,
                    media_type,
                    request_pacer,
                )
            ] = show_id

        results = {}
        for future in as_completed(futures):
            show_id = futures[future]
            try:
                results[show_id] = future.result()
            except Exception as exc:
                results[show_id] = exc
        return results

    @staticmethod
    def _fetch_imdb_lookup(imdb_id, request_pacer):
        request_pacer.wait()
        client = getattr(_tmdb_lookup_thread, 'client', None)
        if client is None:
            client = TMDBClient(session=create_tmdb_session())
            _tmdb_lookup_thread.client = client
        return client.find_by_imdb_id(imdb_id)

    @staticmethod
    def _fetch_tmdb_details(tmdb_id, media_type, request_pacer):
        request_pacer.wait()
        client = getattr(_tmdb_lookup_thread, 'client', None)
        if client is None:
            client = TMDBClient(session=create_tmdb_session())
            _tmdb_lookup_thread.client = client
        return client.get_details(tmdb_id, media_type=media_type)

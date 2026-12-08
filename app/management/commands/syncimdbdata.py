import csv
import gzip
import logging
import os
import re
import tempfile
import time
from collections import defaultdict

import requests
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from app.management.base import LoggableBaseCommand
from app.models import ExternalRating, Show

logger = logging.getLogger(__name__)
IMDB_ID_PATTERN = re.compile(r'(tt\d+)', re.IGNORECASE)

IMDB_DATASETS = {
    'basics': 'title.basics.tsv.gz',
    'ratings': 'title.ratings.tsv.gz',
}
SUPPORTED_TITLE_TYPES = {
    'movie': 'Movie',
    'tvMovie': 'Movie',
    'tvSpecial': 'Movie',
    'tvShort': 'Movie',
    'tvSeries': 'Series',
    'tvMiniSeries': 'Series',
}


class Command(LoggableBaseCommand):
    help = (
        'Downloads the official daily IMDb datasets, updates IMDb ratings, '
        'and optionally adds movies/series missing from the local catalog.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--no-add-missing',
            action='store_false',
            dest='add_missing',
            default=True,
            help='Only update existing shows; do not create missing IMDb titles.',
        )
        parser.add_argument(
            '--types',
            default=','.join(SUPPORTED_TITLE_TYPES),
            help='Comma-separated IMDb titleType values to import.',
        )
        parser.add_argument('--batch-size', type=int, default=5000)

    def handle(self, *args, **options):
        task_started = time.monotonic()
        requested_types = {value.strip() for value in options['types'].split(',') if value.strip()}
        title_types = {
            title_type: SUPPORTED_TITLE_TYPES[title_type]
            for title_type in requested_types
            if title_type in SUPPORTED_TITLE_TYPES
        }
        if not title_types:
            self.stderr.write('No supported IMDb title types were requested.')
            return

        batch_size = max(100, options['batch_size'])
        paths = {}
        try:
            for name, filename in IMDB_DATASETS.items():
                phase_started = time.monotonic()
                paths[name] = self._download_dataset(filename)
                logger.info(
                    'Downloaded IMDb %s dataset to %s in %.1f seconds.',
                    name,
                    paths[name],
                    time.monotonic() - phase_started,
                )

            phase_started = time.monotonic()
            existing_ids = set(
                Show.objects.exclude(imdb_id__isnull=True)
                .exclude(imdb_id='')
                .values_list('imdb_id', flat=True)
            )
            logger.info(
                'Loaded %s existing IMDb IDs in %.1f seconds.',
                len(existing_ids),
                time.monotonic() - phase_started,
            )
            # Older rows may only contain an IMDb URL. Treat those IDs as
            # existing before creating missing records, not just during the
            # later ratings pass, to avoid duplicate catalogue entries.
            phase_started = time.monotonic()
            imdb_url_map = self._build_imdb_url_map()
            existing_ids.update(imdb_url_map)
            logger.info(
                'Built IMDb URL fallback map with %s IDs in %.1f seconds.',
                len(imdb_url_map),
                time.monotonic() - phase_started,
            )
            phase_started = time.monotonic()
            basics_stats = self._process_basics(
                paths['basics'],
                title_types,
                existing_ids,
                options['add_missing'],
                batch_size,
            )
            logger.info(
                'IMDb basics completed: processed=%s, created=%s in %.1f seconds.',
                basics_stats['processed'],
                basics_stats['created'],
                time.monotonic() - phase_started,
            )
            phase_started = time.monotonic()
            rating_sync_started_at = timezone.now()
            rating_stats = self._process_ratings(
                paths['ratings'], batch_size, imdb_url_map, rating_sync_started_at
            )
            logger.info(
                'IMDb ratings batches completed: updated=%s in %.1f seconds.',
                rating_stats['updated'],
                time.monotonic() - phase_started,
            )
            phase_started = time.monotonic()
            unavailable = rating_stats.get('unavailable')
            if unavailable is None:
                unavailable = self._mark_stale_imdb_rating_availability(
                    rating_sync_started_at, rating_stats.get('matched_show_ids', ())
                )
            logger.info(
                'Marked %s stale IMDb ratings unavailable in %.1f seconds.',
                unavailable,
                time.monotonic() - phase_started,
            )
        finally:
            for path in paths.values():
                if path and os.path.exists(path):
                    os.remove(path)

        # This indexed marker is written after every data phase and cleanup
        # succeeded, so it represents a completed ratings sync for the UI.
        logger.info(
            'IMDb sync complete: basics=%s, new=%s, ratings=%s, URL fallbacks=%s, '
            'IDs backfilled=%s, external rows=%s.',
            basics_stats['processed'],
            basics_stats['created'],
            rating_stats['updated'],
            rating_stats['url_fallback'],
            rating_stats['ids_backfilled'],
            rating_stats['external_updated'],
        )
        logger.info('IMDb sync finished in %.1f seconds.', time.monotonic() - task_started)

    def _download_dataset(self, filename):
        base_url = settings.IMDB_DATASET_BASE_URL.rstrip('/')
        url = f'{base_url}/{filename}'
        response = requests.get(url, stream=True, timeout=(30, 180))
        response.raise_for_status()

        tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.tsv.gz')
        downloaded_bytes = 0
        next_progress_log = 64 * 1024 * 1024
        started = time.monotonic()
        try:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    tmp.write(chunk)
                    downloaded_bytes += len(chunk)
                    if downloaded_bytes >= next_progress_log:
                        elapsed = max(time.monotonic() - started, 0.001)
                        logger.info(
                            'Downloading IMDb %s: %.1f MiB received (%.1f MiB/s).',
                            filename,
                            downloaded_bytes / (1024 * 1024),
                            downloaded_bytes / (1024 * 1024) / elapsed,
                        )
                        next_progress_log += 64 * 1024 * 1024
        finally:
            tmp.close()
            response.close()
        return tmp.name

    @staticmethod
    def _rows(path):
        with gzip.open(path, 'rt', encoding='utf-8', newline='') as handle:
            yield from csv.DictReader(handle, delimiter='\t')

    @staticmethod
    def _extract_imdb_id(value):
        match = IMDB_ID_PATTERN.search(value or '')
        return match.group(1).lower() if match else None

    @classmethod
    def _build_imdb_url_map(cls):
        started = time.monotonic()
        url_map = defaultdict(list)
        rows_seen = 0
        rows = (
            Show.objects.filter(imdb_url__isnull=False)
            .exclude(imdb_url='')
            .values_list('id', 'imdb_id', 'imdb_url')
        )
        for show_id, show_imdb_id, imdb_url in rows.iterator(chunk_size=10000):
            rows_seen += 1
            imdb_id = cls._extract_imdb_id(imdb_url)
            # Direct matches are already present in the IMDb ID set and are
            # found by the indexed imdb_id lookup during ratings import. Keep
            # only URL aliases that can actually serve as fallbacks; this
            # avoids retaining a second copy of nearly the whole catalogue.
            if imdb_id and imdb_id != show_imdb_id:
                url_map[imdb_id].append(show_id)
            if rows_seen % 100000 == 0:
                logger.info(
                    'IMDb URL fallback preload: %s rows scanned, %s IDs collected (%.1f seconds).',
                    rows_seen,
                    len(url_map),
                    time.monotonic() - started,
                )
        return dict(url_map)

    def _process_basics(
        self,
        path,
        title_types,
        existing_ids,
        add_missing,
        batch_size,
    ):
        started = time.monotonic()
        to_create = []
        to_fill_year = []
        processed = 0
        created = 0

        for row in self._rows(path):
            title_type = row.get('titleType')
            imdb_id = row.get('tconst')
            if title_type not in title_types or not imdb_id:
                continue

            processed += 1
            if processed % 100000 == 0:
                elapsed = max(time.monotonic() - started, 0.001)
                logger.info(
                    'IMDb basics progress: %s titles inspected, %s created (%.1f titles/s).',
                    processed,
                    created,
                    processed / elapsed,
                )
            if imdb_id in existing_ids:
                year = self._parse_year(row.get('startYear'))
                if year is not None:
                    to_fill_year.append((imdb_id, year))
                if len(to_fill_year) >= batch_size:
                    self._fill_missing_years(to_fill_year)
                    to_fill_year.clear()
                continue

            if not add_missing:
                continue

            primary_title = self._clean_text(row.get('primaryTitle')) or imdb_id
            original_title = self._clean_text(row.get('originalTitle')) or primary_title
            to_create.append(
                Show(
                    imdb_id=imdb_id,
                    imdb_url=f'https://www.imdb.com/title/{imdb_id}/',
                    title=primary_title,
                    original_title=original_title,
                    type=title_types[title_type],
                    year=self._parse_year(row.get('startYear')),
                )
            )
            existing_ids.add(imdb_id)

            if len(to_create) >= batch_size:
                created += len(Show.objects.bulk_create(to_create, ignore_conflicts=True))
                to_create.clear()
                logger.info(
                    'IMDb basics progress: %s titles inspected, %s created.',
                    processed,
                    created,
                )

        if to_fill_year:
            self._fill_missing_years(to_fill_year)
        if to_create:
            created += len(Show.objects.bulk_create(to_create, ignore_conflicts=True))

        return {'processed': processed, 'created': created}

    @staticmethod
    def _fill_missing_years(rows):
        year_by_imdb_id = dict(rows)
        shows = list(
            Show.objects.filter(
                imdb_id__in=year_by_imdb_id,
                year__isnull=True,
            ).only('id', 'imdb_id', 'year')
        )
        for show in shows:
            show.year = year_by_imdb_id[show.imdb_id]
        if shows:
            Show.objects.bulk_update(shows, ['year'], batch_size=1000)

    def _process_ratings(self, path, batch_size, imdb_url_map, updated_at=None):
        if connection.vendor == 'postgresql':
            return self._process_ratings_postgres(path, imdb_url_map, updated_at)

        started = time.monotonic()
        rating_rows = []
        processed = 0
        updated = 0
        url_fallback = 0
        ids_backfilled = 0
        external_updated = 0
        matched_show_ids = set()

        for row in self._rows(path):
            imdb_id = row.get('tconst')
            rating = self._parse_float(row.get('averageRating'))
            votes = self._parse_int(row.get('numVotes'))
            if not imdb_id or rating is None or votes is None:
                continue

            processed += 1
            rating_rows.append((imdb_id, rating, votes))
            if len(rating_rows) >= batch_size:
                batch_started = time.monotonic()
                counts = self._save_rating_batch(rating_rows, imdb_url_map, updated_at)
                updated += counts['updated']
                url_fallback += counts['url_fallback']
                ids_backfilled += counts['ids_backfilled']
                external_updated += counts['external_updated']
                matched_show_ids.update(counts['matched_show_ids'])
                rating_rows.clear()
                logger.info(
                    'IMDb ratings progress: %s rows scanned, %s shows updated; '
                    'batch took %.1f seconds, total %.1f seconds.',
                    processed,
                    updated,
                    time.monotonic() - batch_started,
                    time.monotonic() - started,
                )

        if rating_rows:
            batch_started = time.monotonic()
            counts = self._save_rating_batch(rating_rows, imdb_url_map, updated_at)
            updated += counts['updated']
            url_fallback += counts['url_fallback']
            ids_backfilled += counts['ids_backfilled']
            external_updated += counts['external_updated']
            matched_show_ids.update(counts['matched_show_ids'])
            logger.info(
                'IMDb ratings final batch: %s rows; batch took %.1f seconds, total %.1f seconds.',
                len(rating_rows),
                time.monotonic() - batch_started,
                time.monotonic() - started,
            )

        return {
            'updated': updated,
            'url_fallback': url_fallback,
            'ids_backfilled': ids_backfilled,
            'external_updated': external_updated,
            'matched_show_ids': matched_show_ids,
        }

    def _process_ratings_postgres(self, path, imdb_url_map, updated_at=None):
        """Stream the IMDb dump to PostgreSQL and apply it with set-based joins.

        The previous ORM path selected and CASE-updated thousands of model
        instances per 5,000 input rows. COPY plus indexed joins keeps memory
        bounded and avoids millions of ORM objects and repeated SQL statements.
        """
        updated_at = updated_at or timezone.now()
        started = time.monotonic()
        processed = 0
        stage_table = 'codex_imdb_rating_stage'
        fallback_table = 'codex_imdb_url_fallback_stage'
        matched_table = 'codex_imdb_rating_matches'
        batch_size = 20000
        show_table = connection.ops.quote_name(Show._meta.db_table)
        external_table = connection.ops.quote_name(ExternalRating._meta.db_table)

        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f'CREATE TEMP TABLE {stage_table} ('
                        'imdb_id text PRIMARY KEY, rating double precision NOT NULL, '
                        'votes integer NOT NULL) ON COMMIT PRESERVE ROWS'
                    )
                    cursor.execute(
                        f'CREATE TEMP TABLE {fallback_table} ('
                        'show_id bigint PRIMARY KEY, imdb_id text NOT NULL) ON COMMIT PRESERVE ROWS'
                    )

                raw_connection = connection.connection
                with raw_connection.cursor() as raw_cursor:
                    with raw_cursor.copy(
                        f'COPY {stage_table} (imdb_id, rating, votes) FROM STDIN'
                    ) as copy:
                        for row in self._rows(path):
                            imdb_id = row.get('tconst')
                            rating = self._parse_float(row.get('averageRating'))
                            votes = self._parse_int(row.get('numVotes'))
                            if not imdb_id or rating is None or votes is None:
                                continue
                            copy.write_row((imdb_id, rating, votes))
                            processed += 1
                            if processed % 250000 == 0:
                                self._write_postgres_copy_progress(processed, started)

                    with raw_cursor.copy(
                        f'COPY {fallback_table} (show_id, imdb_id) FROM STDIN'
                    ) as copy:
                        for imdb_id, show_ids in imdb_url_map.items():
                            for show_id in show_ids:
                                copy.write_row((show_id, imdb_id))

                with connection.cursor() as cursor:
                    cursor.execute(
                        f'CREATE TEMP TABLE {matched_table} ON COMMIT PRESERVE ROWS AS '
                        f'SELECT s.id AS show_id, COALESCE(d.rating, f.rating) AS rating, '
                        f'COALESCE(d.votes, f.votes) AS votes '
                        f'FROM {show_table} s '
                        f'LEFT JOIN {stage_table} d ON d.imdb_id = s.imdb_id '
                        f'LEFT JOIN {fallback_table} fm ON fm.show_id = s.id '
                        f'LEFT JOIN {stage_table} f ON f.imdb_id = fm.imdb_id '
                        f'WHERE d.imdb_id IS NOT NULL OR f.imdb_id IS NOT NULL'
                    )
                    cursor.execute(f'CREATE UNIQUE INDEX ON {matched_table} (show_id)')
                    cursor.execute(f'ANALYZE {stage_table}')
                    cursor.execute(f'ANALYZE {fallback_table}')
                    cursor.execute(f'ANALYZE {matched_table}')
                    cursor.execute(
                        f'SELECT count(*) FROM {show_table} s '
                        f'JOIN {matched_table} m ON m.show_id = s.id '
                        f'JOIN {fallback_table} fm ON fm.show_id = s.id '
                        f'LEFT JOIN {stage_table} d ON d.imdb_id = s.imdb_id '
                        f'WHERE d.imdb_id IS NULL'
                    )
                    url_fallback = cursor.fetchone()[0]

            updated = 0
            ids_backfilled = 0
            external_updated = 0
            last_show_id = 0
            batch_no = 0

            while True:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f'SELECT max(show_id) FROM ('
                            f'SELECT show_id FROM {matched_table} '
                            'WHERE show_id > %s ORDER BY show_id LIMIT %s'
                            ') AS batch_ids',
                            [last_show_id, batch_size],
                        )
                        high_show_id = cursor.fetchone()[0]
                        if high_show_id is None:
                            break

                        # Bound the target table as well as the staged rows.
                        # Otherwise PostgreSQL may choose a merge join that scans
                        # the app_show primary-key prefix again for every batch.
                        cursor.execute(
                            f'UPDATE {show_table} s SET imdb_id = fm.imdb_id '
                            f'FROM {fallback_table} fm '
                            f'JOIN {matched_table} m ON m.show_id = fm.show_id '
                            f'WHERE s.id = fm.show_id AND s.id > %s AND s.id <= %s '
                            f'AND m.show_id > %s AND m.show_id <= %s '
                            f'AND (s.imdb_id IS NULL OR s.imdb_id = \'\') '
                            f'AND NOT EXISTS (SELECT 1 FROM {show_table} owner '
                            f'WHERE owner.imdb_id = fm.imdb_id AND owner.id <> s.id)',
                            [last_show_id, high_show_id, last_show_id, high_show_id],
                        )
                        ids_backfilled += cursor.rowcount

                        # Stamp the title only when its IMDb data changed. Keep
                        # metric-triggering fields in the next statement.
                        cursor.execute(
                            f'UPDATE {show_table} s SET imdb_votes = m.votes, '
                            f'imdb_rating_updated_at = %s FROM {matched_table} m '
                            f'WHERE s.id = m.show_id AND s.id > %s AND s.id <= %s '
                            f'AND m.show_id > %s AND m.show_id <= %s '
                            f'AND (s.imdb_votes IS DISTINCT FROM m.votes '
                            f'OR s.imdb_rating IS DISTINCT FROM m.rating '
                            f'OR s.imdb_rating_available IS DISTINCT FROM TRUE)',
                            [
                                updated_at,
                                last_show_id,
                                high_show_id,
                                last_show_id,
                                high_show_id,
                            ],
                        )
                        updated += cursor.rowcount

                        # Ratings affect catalog metric summaries, so update those indexed
                        # fields only for titles whose published rating/availability changed.
                        cursor.execute(
                            f'UPDATE {show_table} s SET imdb_rating = m.rating, '
                            f'imdb_rating_available = TRUE FROM {matched_table} m '
                            f'WHERE s.id = m.show_id AND s.id > %s AND s.id <= %s '
                            f'AND m.show_id > %s AND m.show_id <= %s '
                            f'AND (s.imdb_rating IS DISTINCT FROM m.rating '
                            f'OR s.imdb_rating_available IS DISTINCT FROM TRUE)',
                            [last_show_id, high_show_id, last_show_id, high_show_id],
                        )
                        cursor.execute(
                            f'UPDATE {external_table} er SET imdb = m.rating, updated_at = %s '
                            f'FROM {matched_table} m WHERE er.show_id = m.show_id '
                            f'AND er.show_id > %s AND er.show_id <= %s '
                            f'AND m.show_id > %s AND m.show_id <= %s '
                            f'AND er.imdb IS DISTINCT FROM m.rating',
                            [updated_at, last_show_id, high_show_id, last_show_id, high_show_id],
                        )
                        external_updated += cursor.rowcount

                last_show_id = high_show_id
                batch_no += 1
                logger.info(
                    'IMDb PostgreSQL update batch %s committed through show ID %s; '
                    'updated=%s, ExternalRating=%s, elapsed=%.1f seconds.',
                    batch_no,
                    last_show_id,
                    updated,
                    external_updated,
                    time.monotonic() - started,
                )

            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f'UPDATE {show_table} s SET imdb_rating_available = FALSE, '
                        f'imdb_rating_updated_at = %s '
                        f'WHERE s.imdb_rating_available IS TRUE '
                        f'AND NOT EXISTS (SELECT 1 FROM {matched_table} m '
                        f'WHERE m.show_id = s.id)',
                        [updated_at],
                    )
                    unavailable = cursor.rowcount
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP TABLE IF EXISTS {matched_table}')
                cursor.execute(f'DROP TABLE IF EXISTS {fallback_table}')
                cursor.execute(f'DROP TABLE IF EXISTS {stage_table}')

        logger.info(
            'IMDb PostgreSQL COPY completed: %s rows scanned, %s shows updated, '
            '%s ExternalRating rows updated, %s IMDb IDs backfilled in %.1f seconds.',
            processed,
            updated,
            external_updated,
            ids_backfilled,
            time.monotonic() - started,
        )
        return {
            'updated': updated,
            'url_fallback': url_fallback,
            'ids_backfilled': ids_backfilled,
            'external_updated': external_updated,
            'unavailable': unavailable,
        }

    def _write_postgres_copy_progress(self, processed, started):
        elapsed = max(time.monotonic() - started, 0.001)
        # Do not use the database-backed logger while COPY is running on this
        # connection. It would issue an ORM INSERT on the same connection and
        # abort this transaction.
        self.stdout.write(
            'IMDb PostgreSQL COPY progress: '
            f'{processed} rating rows received ({processed / elapsed:.1f} rows/s).'
        )

    @classmethod
    def _save_rating_batch(cls, rows, imdb_url_map, updated_at=None):
        ids = [row[0] for row in rows]
        values = {imdb_id: (rating, votes) for imdb_id, rating, votes in rows}
        fallback_show_ids = {
            show_id for imdb_id in ids for show_id in imdb_url_map.get(imdb_id, ())
        }
        shows = list(
            Show.objects.filter(Q(imdb_id__in=ids) | Q(id__in=fallback_show_ids)).only(
                'id',
                'imdb_id',
                'imdb_url',
                'imdb_rating',
                'imdb_votes',
                'imdb_rating_available',
                'imdb_rating_updated_at',
            )
        )
        if not shows:
            return {
                'updated': 0, 'url_fallback': 0, 'ids_backfilled': 0,
                'external_updated': 0, 'matched_show_ids': set(),
            }

        owned_ids = {show.imdb_id for show in shows if show.imdb_id in values}
        url_fallback = 0
        ids_backfilled = 0
        shows_to_update = []
        matched_shows = []
        matched_show_ids = set()
        shows_with_backfilled_ids = []
        shows_with_availability_to_update = []

        for show in shows:
            direct_value = values.get(show.imdb_id)
            url_imdb_id = cls._extract_imdb_id(show.imdb_url)
            url_value = values.get(url_imdb_id)
            value = direct_value or url_value
            if value is None:
                continue

            if direct_value is None:
                url_fallback += 1

            rating_changed = show.imdb_rating != value[0]
            votes_changed = show.imdb_votes != value[1]
            availability_changed = not show.imdb_rating_available
            show.imdb_rating, show.imdb_votes = value
            if not show.imdb_rating_available:
                shows_with_availability_to_update.append(show.id)
            show.imdb_rating_available = True
            matched_shows.append(show)
            matched_show_ids.add(show.id)
            if not show.imdb_id and url_imdb_id and url_imdb_id not in owned_ids:
                show.imdb_id = url_imdb_id
                owned_ids.add(url_imdb_id)
                ids_backfilled += 1
                shows_with_backfilled_ids.append(show)
            if rating_changed or votes_changed or availability_changed:
                shows_to_update.append(show)

        if not matched_shows:
            return {
                'updated': 0, 'url_fallback': 0, 'ids_backfilled': 0,
                'external_updated': 0, 'matched_show_ids': matched_show_ids,
            }

        updated_at = updated_at or timezone.now()
        for show in shows_to_update:
            show.imdb_rating_updated_at = updated_at

        # Keep the unique/indexed imdb_id column out of the large rating CASE
        # update. Most matched shows already have the same ID; update it only
        # for the small URL-fallback subset that actually needs backfilling.
        if shows_with_backfilled_ids:
            Show.objects.bulk_update(shows_with_backfilled_ids, ['imdb_id'], batch_size=1000)

        # A 5,000-row IMDb input batch can match several thousand Shows. Use
        # one bounded CASE update per batch instead of splitting it into five
        # smaller statements; Django still applies the backend's parameter
        # limit (for example, SQLite's lower limit) internally.
        rating_update_batch_size = min(max(len(rows), 1000), 5000)
        Show.objects.bulk_update(
            shows_to_update,
            [
                'imdb_rating',
                'imdb_votes',
                'imdb_rating_updated_at',
            ],
            batch_size=rating_update_batch_size,
        )
        if shows_with_availability_to_update:
            Show.objects.filter(
                id__in=shows_with_availability_to_update,
                imdb_rating_available=False,
            ).update(imdb_rating_available=True)

        show_id_to_rating = {show.id: show.imdb_rating for show in matched_shows}
        external_rows = list(
            ExternalRating.objects.filter(show_id__in=show_id_to_rating).only(
                'id', 'show_id', 'imdb', 'updated_at'
            )
        )
        external_rows_to_update = []
        for external in external_rows:
            rating = show_id_to_rating[external.show_id]
            if external.imdb == rating:
                continue
            external.imdb = rating
            external.updated_at = updated_at
            external_rows_to_update.append(external)
        if external_rows_to_update:
            ExternalRating.objects.bulk_update(
                external_rows_to_update,
                ['imdb', 'updated_at'],
                batch_size=rating_update_batch_size,
            )

        return {
            'updated': len(shows_to_update),
            'url_fallback': url_fallback,
            'ids_backfilled': ids_backfilled,
            'external_updated': len(external_rows_to_update),
            'matched_show_ids': matched_show_ids,
        }

    @staticmethod
    def _mark_stale_imdb_rating_availability(sync_started_at, matched_show_ids=()):
        updated = 0
        last_id = 0
        matched_show_ids = set(matched_show_ids)
        while True:
            available_ids = list(
                Show.objects.filter(imdb_rating_available=True, id__gt=last_id)
                .order_by('id')
                .values_list('id', flat=True)[:10000]
            )
            if not available_ids:
                return updated
            last_id = available_ids[-1]
            stale_ids = [show_id for show_id in available_ids if show_id not in matched_show_ids]
            if stale_ids:
                updated += Show.objects.filter(
                    id__in=stale_ids, imdb_rating_available=True
                ).update(
                    imdb_rating_available=False,
                    imdb_rating_updated_at=sync_started_at,
                )

    @staticmethod
    def _clean_text(value):
        return value.strip() if value and value != r'\N' else None

    @staticmethod
    def _parse_year(value):
        value = Command._clean_text(value)
        return int(value) if value and value.isdigit() else None

    @staticmethod
    def _parse_float(value):
        value = Command._clean_text(value)
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_int(value):
        value = Command._clean_text(value)
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

"""Fresh diagnostics for possible cross-source series duplicates."""

from django.db import connection

from shared.constants import SERIES_TYPES


def calculate_series_duplicate_candidates():
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*) FROM (
                SELECT lower(trim(title)), lower(trim(original_title)), type, year
                FROM app_show
                WHERE type=ANY(%s) AND NOT ignore_collision AND NOT is_3d
                  AND (kinopub_id IS NOT NULL OR tmdb_id IS NOT NULL)
                  AND year IS NOT NULL AND length(trim(title)) > 0
                  AND length(trim(original_title)) > 0
                GROUP BY lower(trim(title)), lower(trim(original_title)), type, year
                HAVING bool_or(kinopub_id IS NOT NULL)
                   AND bool_or(kinopub_id IS NULL AND tmdb_id IS NOT NULL)
            ) candidates
            """,
            [list(SERIES_TYPES)],
        )
        return [{'name': 'series_duplicate_candidates', 'value': cursor.fetchone()[0]}]

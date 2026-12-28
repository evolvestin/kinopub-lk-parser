"""Fresh diagnostics for possible cross-source series duplicates."""

from django.db import connection

from shared.constants import SERIES_TYPES


def calculate_series_duplicate_candidates():
    from app.services.health_metric_reviews import reviewed_group_counts, series_groups
    sql, params = series_groups()
    return [{'name': 'series_duplicate_candidates', **reviewed_group_counts('series', sql, params)}]


def calculate_shared_series_tmdb_ids():
    """Count current duplicate groups across direct and verified linked IDs."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH identities AS (
                SELECT id AS show_id, tmdb_id FROM app_show
                WHERE type = ANY(%s) AND tmdb_id IS NOT NULL
                UNION
                SELECT s.id, l.tmdb_id FROM app_show s
                JOIN app_seriestmdblink l ON l.show_id = s.id
                WHERE s.type = ANY(%s) AND l.title_verified
            )
            SELECT count(*) FROM (
                SELECT tmdb_id FROM identities GROUP BY tmdb_id HAVING count(*) > 1
            ) duplicates
            """,
            [list(SERIES_TYPES), list(SERIES_TYPES)],
        )
        return [{'name': 'shared_series_tmdb_ids', 'value': cursor.fetchone()[0]}]

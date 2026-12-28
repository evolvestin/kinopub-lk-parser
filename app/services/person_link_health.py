"""Fresh database diagnostics for person and director credit links."""

from django.db import connection, transaction
from shared.constants import DIRECTOR_ROLES

def _count(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def run_fast_person_link_check(check):
    """Run each independent diagnostic with the report's statement timeout."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL jit = off")
        cursor.execute("SET LOCAL enable_parallel_hash = off")
        return check()


def calculate_repeated_director_links_metric():
    """Count titles with director credits on multiple rows of one person."""
    from app.services.metrics import _heavy_metric_query
    with _heavy_metric_query('128MB', timeout_ms=900_000) as cursor:
        cursor.execute("SET LOCAL jit=off")
        cursor.execute("SET LOCAL enable_parallel_hash=off")
        cursor.execute("""
          CREATE TEMP TABLE health_director_credits ON COMMIT DROP AS
          SELECT show_id,person_id,canonical_person_id FROM app_showcrew
          WHERE profession=ANY(%s) OR en_profession=ANY(%s)
        """, [list(DIRECTOR_ROLES), list(DIRECTOR_ROLES)])
        cursor.execute("ANALYZE health_director_credits")
        cursor.execute("""
          CREATE TEMP TABLE health_multi_director_shows ON COMMIT DROP AS
          SELECT show_id FROM health_director_credits
          GROUP BY show_id HAVING count(DISTINCT person_id)>1
        """)
        cursor.execute("CREATE UNIQUE INDEX ON health_multi_director_shows (show_id)")
        cursor.execute("ANALYZE health_multi_director_shows")
        total = _count("""
          SELECT count(*) FROM (
            SELECT c.show_id, coalesce(p.master_person_id,c.canonical_person_id,p.id)
            FROM health_director_credits c
            JOIN health_multi_director_shows s ON s.show_id=c.show_id
            JOIN app_person p ON p.id=c.person_id
            GROUP BY 1,2 HAVING count(DISTINCT c.person_id)>1
          ) groups
        """)
        cursor.execute("DROP TABLE health_director_credits,health_multi_director_shows")
    return [{'name': 'director_links', 'value': total}]


def calculate_same_name_director_candidates_metric():
    """Count current name groups requiring review, retaining reviewed totals."""
    from app.services.health_metric_reviews import staged_director_counts
    from app.services.metrics import _heavy_metric_query
    with _heavy_metric_query('128MB', timeout_ms=900_000) as cursor:
        cursor.execute("SET LOCAL jit = off")
        cursor.execute("SET LOCAL enable_parallel_hash = off")
        counts = staged_director_counts()
    return [{'name': 'director_candidates', **counts}]


def calculate_duplicate_kp_person_ids_metric():
    """Count source IDs assigned to multiple root people."""
    total = _count("""SELECT count(*) FROM (
        SELECT kinopoisk_person_id FROM app_person
        WHERE master_person_id IS NULL AND kinopoisk_person_id IS NOT NULL
        GROUP BY kinopoisk_person_id HAVING count(*) > 1
    ) groups""")
    return [{'name': 'kp_person_ids', 'value': total}]


PERSON_LINK_HEALTH_CHECKS = (
    ("\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0435 \u0441\u0432\u044f\u0437\u0438 \u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u043e\u0432", calculate_repeated_director_links_metric, 'value'),
    ("\u041e\u0434\u043d\u043e\u0438\u043c\u0451\u043d\u043d\u044b\u0435 \u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u044b \u0432 \u043e\u0434\u043d\u043e\u043c \u0442\u0430\u0439\u0442\u043b\u0435 (\u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c)", calculate_same_name_director_candidates_metric, 'value'),
    ("\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0435 KP ID \u043f\u0435\u0440\u0441\u043e\u043d", calculate_duplicate_kp_person_ids_metric, 'value'),
)

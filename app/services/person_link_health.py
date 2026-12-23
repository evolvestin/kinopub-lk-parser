"""Fresh database diagnostics for person and director credit links."""

from django.db import connection, transaction

def _count(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def run_fast_person_link_check(check):
    """Bound each independent diagnostic in the public report."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '1500ms'")
        cursor.execute("SET LOCAL jit = off")
        return check()


def calculate_repeated_director_links_metric():
    """Count titles with director credits on multiple rows of one person."""
    total = _count(
        "SELECT count(*) FROM app_director_health_group WHERE kind=1 AND members > 1"
    )
    return [{'name': 'director_links', 'value': total}]


def calculate_same_name_director_candidates_metric():
    """Count title/name groups with distinct people requiring review."""
    total = _count(
        "SELECT count(*) FROM app_director_health_group WHERE kind=2 AND members > 1"
    )
    return [{'name': 'director_candidates', 'value': total}]


def calculate_duplicate_kp_person_ids_metric():
    """Count source IDs assigned to multiple root people."""
    total = _count("SELECT count(*) FROM app_kp_health_group WHERE members > 1")
    return [{'name': 'kp_person_ids', 'value': total}]


PERSON_LINK_HEALTH_CHECKS = (
    ("\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0435 \u0441\u0432\u044f\u0437\u0438 \u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u043e\u0432", calculate_repeated_director_links_metric, 'value'),
    ("\u041e\u0434\u043d\u043e\u0438\u043c\u0451\u043d\u043d\u044b\u0435 \u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u044b \u0432 \u043e\u0434\u043d\u043e\u043c \u0442\u0430\u0439\u0442\u043b\u0435 (\u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c)", calculate_same_name_director_candidates_metric, 'value'),
    ("\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0435 KP ID \u043f\u0435\u0440\u0441\u043e\u043d", calculate_duplicate_kp_person_ids_metric, 'value'),
)

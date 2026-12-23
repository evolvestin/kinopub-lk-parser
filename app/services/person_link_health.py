"""Fresh database diagnostics for person and director credit links."""

from django.db import connection, transaction

from app.services.director_credit_reconciliation import DIRECTOR_NAMES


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
    roles = sorted(DIRECTOR_NAMES)
    total = _count(
        """
        SELECT count(*) FROM (
            SELECT show_id, root_id
            FROM (
                SELECT c.show_id, c.person_id, c.canonical_person_id AS root_id
                FROM app_showcrew c
                WHERE (c.profession = ANY(%s) OR c.en_profession = ANY(%s))
                  AND c.canonical_person_id IS NOT NULL
                UNION ALL
                SELECT c.show_id, c.person_id, coalesce(p.master_person_id, p.id)
                FROM app_showcrew c JOIN app_person p ON p.id = c.person_id
                WHERE (c.profession = ANY(%s) OR c.en_profession = ANY(%s))
                  AND c.canonical_person_id IS NULL
            ) credits
            GROUP BY show_id, root_id
            HAVING min(person_id) <> max(person_id)
        ) groups
        """,
        [roles, roles, roles, roles],
    )
    return [{'name': 'director_links', 'value': total}]


def calculate_same_name_director_candidates_metric():
    """Count title/name groups with distinct people requiring review."""
    roles = sorted(DIRECTOR_NAMES)
    total = _count(
        """
        WITH multi AS MATERIALIZED (
            SELECT show_id, array_agg(DISTINCT person_id) AS people
            FROM app_showcrew
            WHERE profession = ANY(%s) OR en_profession = ANY(%s)
            GROUP BY show_id
            HAVING count(canonical_person_id) <> count(*)
                OR min(canonical_person_id) <> max(canonical_person_id)
        )
        SELECT count(*) FROM (
            SELECT m.show_id, lower(btrim(p.name))
            FROM multi m
            CROSS JOIN LATERAL unnest(m.people) v(id)
            CROSS JOIN LATERAL (
                SELECT name, master_person_id, id FROM app_person
                WHERE id = v.id OFFSET 0
            ) p
            WHERE p.name IS NOT NULL AND btrim(p.name) <> ''
            GROUP BY m.show_id, lower(btrim(p.name))
            HAVING min(coalesce(p.master_person_id, p.id))
                <> max(coalesce(p.master_person_id, p.id))
        ) groups
        """,
        [roles, roles],
    )
    return [{'name': 'director_candidates', 'value': total}]


def calculate_duplicate_kp_person_ids_metric():
    """Count source IDs assigned to multiple root people."""
    total = _count(
        """
        SELECT count(*) FROM (
            SELECT kinopoisk_person_id
            FROM app_person
            WHERE master_person_id IS NULL AND kinopoisk_person_id IS NOT NULL
            GROUP BY kinopoisk_person_id
            HAVING min(id) <> max(id)
        ) groups
        """
    )
    return [{'name': 'kp_person_ids', 'value': total}]


PERSON_LINK_HEALTH_CHECKS = (
    ("\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0435 \u0441\u0432\u044f\u0437\u0438 \u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u043e\u0432", calculate_repeated_director_links_metric, 'value'),
    ("\u041e\u0434\u043d\u043e\u0438\u043c\u0451\u043d\u043d\u044b\u0435 \u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u044b \u0432 \u043e\u0434\u043d\u043e\u043c \u0442\u0430\u0439\u0442\u043b\u0435 (\u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c)", calculate_same_name_director_candidates_metric, 'value'),
    ("\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0435 KP ID \u043f\u0435\u0440\u0441\u043e\u043d", calculate_duplicate_kp_person_ids_metric, 'value'),
)

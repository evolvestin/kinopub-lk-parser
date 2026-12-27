"""Remove redundant director links while retaining source Person identities."""

from django.db import connection, transaction

from app.models import Show, ShowCrew
from app.services.director_credit_reconciliation import mark_director_stats_dirty
from shared.constants import DIRECTOR_ROLES


@transaction.atomic
def deduplicate_director_credits(show_ids, *, apply=True):
    """Only collapse links with an established canonical identity on one show."""
    show_ids = sorted(set(show_ids))
    if not show_ids:
        return 0
    if apply:
        # Serialize repairs for the same titles in a stable order.
        list(Show.objects.select_for_update().filter(pk__in=show_ids)
             .order_by('pk').values_list('pk', flat=True))
    with connection.cursor() as cursor:
        cursor.execute(
            """
            WITH ranked AS (
                SELECT c.id, row_number() OVER (
                    PARTITION BY c.show_id, coalesce(p.master_person_id, c.canonical_person_id, p.id)
                    ORDER BY (c.person_id = coalesce(p.master_person_id, c.canonical_person_id, p.id)) DESC,
                             c.id
                ) AS position
                FROM app_showcrew c JOIN app_person p ON p.id = c.person_id
                WHERE c.show_id = ANY(%s)
                  AND (c.profession = ANY(%s) OR c.en_profession = ANY(%s))
            )
            SELECT id FROM ranked WHERE position > 1
            """,
            [show_ids, list(DIRECTOR_ROLES), list(DIRECTOR_ROLES)],
        )
        credit_ids = [row[0] for row in cursor.fetchall()]
    if apply and credit_ids:
        ShowCrew.objects.filter(pk__in=credit_ids).delete()
        mark_director_stats_dirty(show_ids)
    return len(credit_ids)

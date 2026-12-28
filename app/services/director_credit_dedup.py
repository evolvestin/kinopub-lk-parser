"""Remove redundant director links while retaining source Person identities."""

from django.db import connection, transaction
from django.db.models import Q

from app.models import Person, RejectedPersonPhoto, SeriesParticipation, SeriesPersonIdentity, Show, ShowCrew
from app.services.director_credit_reconciliation import mark_director_stats_dirty
from app.services.person_matching import normalize_person_name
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


@transaction.atomic
def reconcile_sourceless_director_credits(show, crew):
    """Remove a lone source-less duplicate when the TMDB director is confirmed."""
    if not isinstance(crew, list):
        return 0
    source_names = {}
    for item in crew:
        if not isinstance(item, dict) or item.get('job') != 'Director' or not item.get('id'):
            continue
        for field in ('name', 'original_name'):
            name = normalize_person_name(item.get(field))
            if name:
                source_names.setdefault(name, set()).add(item['id'])
    if not source_names:
        return 0
    roles = Q(profession__in=DIRECTOR_ROLES) | Q(en_profession__in=DIRECTOR_ROLES)
    credits = list(ShowCrew.objects.filter(show=show).filter(roles).select_related('person'))
    removed = 0
    for credit in credits:
        person = credit.person
        if (person.master_person_id or person.tmdb_id or person.kinopoisk_person_id
                or person.kp_photo_url or person.tmdb_photo_url):
            continue
        name = normalize_person_name(person.name)
        ids = source_names.get(name, set())
        if len(ids) != 1:
            continue
        matches = [other for other in credits if other.person_id != person.id
                   and not other.person.master_person_id
                   and name in {normalize_person_name(other.person.name),
                                normalize_person_name(other.person.en_name)}
                   and (other.person.tmdb_id in ids or (
                       not other.person.tmdb_id and other.person.kinopoisk_person_id and other.person.en_name
                       and any(normalize_person_name(other.person.en_name) in {
                           normalize_person_name(item.get('name')), normalize_person_name(item.get('original_name'))
                       } and item.get('id') in ids for item in crew if isinstance(item, dict))
                   ))]
        if len(matches) != 1:
            continue
        person = Person.objects.select_for_update().get(pk=person.pk)
        if (person.master_person_id or person.tmdb_id or person.kinopoisk_person_id
                or person.kp_photo_url or person.tmdb_photo_url
                or normalize_person_name(person.name) != name):
            continue
        deleted, _ = ShowCrew.objects.filter(pk=credit.pk, show=show, person=person).delete()
        removed += int(bool(deleted))
        if (deleted and not ShowCrew.objects.filter(Q(person_id=person.id) | Q(canonical_person_id=person.id)).exists()
                and not SeriesParticipation.objects.filter(person_id=person.id).exists()
                and not SeriesPersonIdentity.objects.filter(
                    Q(local_person_id=person.id) | Q(tmdb_person_id=person.id)).exists()
                and not RejectedPersonPhoto.objects.filter(person_id=person.id).exists()
                and not Person.objects.filter(master_person_id=person.id).exists()):
            # Preserve the source-less row as an alias of the source-confirmed credit.
            Person.objects.filter(pk=person.id).update(master_person_id=matches[0].person_id)
    if removed:
        mark_director_stats_dirty([show.pk])
    return removed

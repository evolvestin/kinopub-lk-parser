"""Global participation counts from source-reported series aggregates."""

from collections import defaultdict

from django.db import connection
from django.db.models import Q

from app.models import Person, SeriesParticipation, SeriesPersonIdentity
from shared.constants import PROFESSION_TRANS_MAP


def _trusted_rows(queryset):
    return queryset.filter(
        ~Q(source__in=('tmdb', 'tmdb_episode')) | Q(show__tmdb_id__isnull=False)
        | Q(show__series_tmdb_link__title_verified=True)
    )


def _preferred_counts(rows):
    # Sources describe the same episodes. Never add their counts together.
    grouped = defaultdict(lambda: defaultdict(set))
    for key, source, count in rows:
        if count is not None:
            grouped[key][source].add(count)
    result = {}
    for key, sources in grouped.items():
        for source in sorted(sources, key=lambda s: ({'tmdb': 0, 'tmdb_episode': 1}.get(s, 2), s)):
            if len(sources[source]) == 1:
                result[key] = next(iter(sources[source]))
                break
    return result


def person_episode_participation(person_ids, show_ids=None):
    linked_ids = SeriesPersonIdentity.objects.filter(
        local_person_id__in=person_ids
    ).values('tmdb_person_id')
    rows = _trusted_rows(SeriesParticipation.objects.filter(
        Q(person_id__in=person_ids) | Q(person_id__in=linked_ids)
    )).values_list(
        'show_id', 'show__tmdb_id', 'show__series_tmdb_link__tmdb_id', 'role', 'source', 'episode_count'
    )
    rows = list(rows)
    counts = _preferred_counts(((sid, role), source, n) for sid, _, _, role, source, n in rows)
    catalog_counts = _preferred_counts(
        (((tmdb or linked or -sid), role), source, n) for sid, tmdb, linked, role, source, n in rows
    )
    by_role = defaultdict(int)
    by_show = defaultdict(dict)
    for (sid, role), n in counts.items():
        if show_ids is None or sid in show_ids:
            by_show[sid][role] = n
    for (_, role), n in catalog_counts.items():
        by_role[role] += n
    return {'by_role': dict(by_role), 'by_show': dict(by_show)}


def show_episode_participation(show_id):
    labels = {en.casefold(): ru for ru, en in PROFESSION_TRANS_MAP.items()}
    rows = _trusted_rows(SeriesParticipation.objects.filter(show_id=show_id)).values_list(
        'person__master_person_id', 'person_id', 'person__series_identity__local_person_id',
        'person__series_identity__local_person__master_person_id', 'role', 'source', 'episode_count'
    )
    counts = _preferred_counts(
        (((labels.get(role, role), local_master or local or master or pid), source, n)
         for master, pid, local, local_master, role, source, n in rows)
    )
    return counts


def global_episode_participation(limit=5, history=None, roles=None):
    """Rank confirmed participation, optionally within titles in a history queryset."""
    filters, params = [], []
    if history is not None:
        sql, values = history.order_by().values('show_id').query.sql_with_params()
        filters.append(f'AND c.show_id IN ({sql})')
        params.extend(values)
    if roles is not None:
        filters.append('AND c.role = ANY(%s)')
        params.append(list(roles))
    extra = ' '.join(filters)
    show_column = ', min(s.id) AS local_show_id' if history is not None else ''
    preferred_column = ', local_show_id' if history is not None else ''
    count_column = ', array_agg(local_show_id) AS show_ids' if history is not None else ''
    result_column = ', show_ids' if history is not None else ''
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            WITH source_counts AS (
                SELECT coalesce(lp.master_person_id,lp.id,p.master_person_id,p.id) AS person_id,
                    coalesce(s.tmdb_id, sl.tmdb_id, -s.id) AS show_id,
                    c.role, c.source, min(c.episode_count) AS episode_count {show_column}
                FROM app_seriesparticipation c JOIN app_person p ON p.id=c.person_id
                JOIN app_show s ON s.id=c.show_id
                LEFT JOIN app_seriestmdblink sl ON sl.show_id=s.id
                LEFT JOIN app_seriespersonidentity i ON i.tmdb_person_id=p.id
                LEFT JOIN app_person lp ON lp.id=i.local_person_id
                WHERE c.episode_count IS NOT NULL AND
                    (c.source NOT IN ('tmdb', 'tmdb_episode') OR s.tmdb_id IS NOT NULL OR sl.title_verified)
                    {extra}
                GROUP BY 1, 2, 3, 4 HAVING count(DISTINCT c.episode_count)=1
            ), preferred AS (
                SELECT DISTINCT ON (person_id, show_id, role)
                    person_id, show_id, role, episode_count {preferred_column} FROM source_counts
                ORDER BY person_id, show_id, role,
                    CASE source WHEN 'tmdb' THEN 0 WHEN 'tmdb_episode' THEN 1 ELSE 2 END, source
            ), counts AS (
                SELECT person_id, role, sum(episode_count) AS episodes, count(*) AS shows {count_column}
                FROM preferred GROUP BY person_id, role
            ), ranked AS (
                SELECT *, row_number() OVER (
                    PARTITION BY role ORDER BY episodes DESC, person_id
                ) AS rank FROM counts
            )
            SELECT person_id, role, episodes, shows {result_column} FROM ranked
            WHERE rank <= %s ORDER BY role, rank
            """,
            [*params, limit],
        )
        rows = cursor.fetchall()
    people = Person.objects.in_bulk({row[0] for row in rows})
    groups = defaultdict(list)
    for row in rows:
        person_id, role, episodes, shows = row[:4]
        person = people.get(person_id)
        if person:
            groups[role].append({
                'id': person_id, 'name': person.name, 'photo_url': person.photo_url,
                'episodes': int(episodes), 'shows': shows,
                **({'show_ids': row[4]} if history is not None else {}),
            })
    return dict(groups)

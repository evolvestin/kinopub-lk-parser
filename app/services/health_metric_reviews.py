"""Fresh candidate queries with scoped, invalidatable review decisions."""

from django.db import connection, transaction
from django.db.models import Count, Exists, F, Func, JSONField, OuterRef, Q, TextField
from django.db.models.functions import Cast, MD5

from app.models import HealthMetricReview
from shared.constants import DIRECTOR_ROLES, SERIES_TYPES


def person_fingerprint(*, outer=False):
    ref = OuterRef if outer else F
    values = Func(
        ref('name'), ref('en_name'), ref('tmdb_id'), ref('kinopoisk_person_id'),
        ref('kp_photo_url'), ref('tmdb_photo_url'), ref('master_person_id'),
        function='jsonb_build_array', output_field=JSONField(),
    )
    return MD5(Cast(values, TextField()))


def person_review_query(queryset):
    review = HealthMetricReview.objects.filter(
        kind='unused_person', subject=Cast(OuterRef('pk'), TextField()),
        fingerprint=person_fingerprint(outer=True),
    )
    # Source-less old rows cannot be identified. New rows remain visible for 30 days.
    from datetime import timedelta
    from django.utils import timezone
    no_identity = (
        Q(tmdb_id__isnull=True, kinopoisk_person_id__isnull=True, created_at__lt=timezone.now()-timedelta(days=30))
        & (Q(kp_photo_url__isnull=True) | Q(kp_photo_url=''))
        & (Q(tmdb_photo_url__isnull=True) | Q(tmdb_photo_url=''))
    )
    excluded = Q(Exists(review)) | no_identity
    return queryset, excluded


def unused_review_counts(*, audit_ids=False, scope=None, store=False):
    """Compute trusted episode owners once for this fresh diagnostic."""
    from app.models import ShowCrew

    null_canonical = ShowCrew.objects.filter(canonical_person__isnull=True).exists()
    fallback = """
      UNION
      SELECT coalesce(p.master_person_id,p.id) FROM app_showcrew c
        JOIN app_person p ON p.id=c.person_id WHERE c.canonical_person_id IS NULL
    """ if null_canonical else ''
    with transaction.atomic(), connection.cursor() as cursor:
        if scope is not None:
            cursor.execute("CREATE TEMP TABLE health_scope_aliases ON COMMIT DROP AS SELECT id FROM app_person WHERE id=ANY(%s) OR master_person_id=ANY(%s)", [scope, scope])
            cursor.execute("CREATE UNIQUE INDEX ON health_scope_aliases(id)")
            cursor.execute("ANALYZE health_scope_aliases")
        def execute(sql):
            if scope is not None:
                sql = sql.replace("WHERE c.role<>''", """WHERE (c.person_id IN (SELECT id FROM health_scope_aliases)
                    OR c.person_id IN (SELECT i.tmdb_person_id FROM app_seriespersonidentity i
                      JOIN health_scope_aliases a ON a.id=i.local_person_id)) AND c.role<>''""")
                sql = sql.replace("WHERE canonical_person_id IS NOT NULL", "WHERE canonical_person_id IS NOT NULL AND canonical_person_id IN (SELECT id FROM health_scope_aliases)")
                sql = sql.replace("WHERE c.canonical_person_id IS NULL", "WHERE c.canonical_person_id IS NULL AND c.person_id IN (SELECT id FROM health_scope_aliases)")
                sql = sql.replace("WHERE p.master_person_id IS NULL AND coalesce", "WHERE p.id IN (SELECT id FROM health_scope_aliases) AND p.master_person_id IS NULL AND coalesce")
            cursor.execute(sql)
        selection = ("array_agg(id) FILTER (WHERE NOT coalesce(deferred,false)), "
                     "count(*) FILTER (WHERE deferred)" if audit_ids else
                     "count(*) FILTER (WHERE NOT coalesce(deferred,false)), "
                     "count(*) FILTER (WHERE deferred)")
        execute("""
          CREATE TEMP TABLE health_episode_roots ON COMMIT DROP AS
          WITH episode_people AS MATERIALIZED (
            SELECT DISTINCT c.person_id FROM app_seriesparticipation c
            JOIN app_show s ON s.id=c.show_id
            LEFT JOIN app_seriestmdblink l ON l.show_id=s.id
            WHERE c.role<>'' AND c.source<>'' AND
              (c.source NOT IN ('tmdb','tmdb_episode') OR s.tmdb_id IS NOT NULL OR l.title_verified)
          )
            SELECT coalesce(p.master_person_id,p.id) AS id FROM episode_people e
              JOIN app_person p ON p.id=e.person_id
            UNION
            SELECT coalesce(p.master_person_id,p.id) FROM episode_people e
              JOIN app_seriespersonidentity i ON i.tmdb_person_id=e.person_id
              JOIN app_person p ON p.id=i.local_person_id
        """)
        execute("CREATE UNIQUE INDEX ON health_episode_roots (id)")
        execute("ANALYZE health_episode_roots")
        execute(f"""
          CREATE TEMP TABLE health_crew_roots ON COMMIT DROP AS
            SELECT DISTINCT canonical_person_id AS id FROM app_showcrew
              WHERE canonical_person_id IS NOT NULL
            {fallback}
        """)
        execute("CREATE UNIQUE INDEX ON health_crew_roots (id)")
        execute("ANALYZE health_crew_roots")
        final_selection = ("""INSERT INTO app_health_unused_summary(person_id,value,excluded)
            SELECT id,count(*) FILTER (WHERE NOT coalesce(deferred,false)),
              count(*) FILTER (WHERE deferred) FROM candidates GROUP BY id"""
            if store else f"SELECT {selection} FROM candidates")
        execute(f"""
          WITH candidate_ids AS MATERIALIZED (
            SELECT p.id, p.name, p.en_name, p.tmdb_id, p.kinopoisk_person_id,
                   p.kp_photo_url, p.tmdb_photo_url, p.master_person_id, p.created_at
            FROM app_person p
            LEFT JOIN health_crew_roots c ON c.id=p.id
            LEFT JOIN health_episode_roots e ON e.id=p.id
            WHERE p.master_person_id IS NULL AND coalesce(c.id,-1)=-1 AND coalesce(e.id,-1)=-1
          ), candidates AS (
            SELECT p.id, (
              (r.id IS NOT NULL AND r.fingerprint = CASE WHEN r.id IS NOT NULL THEN
                md5(jsonb_build_array(p.name,p.en_name,p.tmdb_id,p.kinopoisk_person_id,
                    p.kp_photo_url,p.tmdb_photo_url,p.master_person_id)::text) END)
              OR (p.tmdb_id IS NULL AND p.kinopoisk_person_id IS NULL
                  AND coalesce(p.kp_photo_url,'')='' AND coalesce(p.tmdb_photo_url,'')=''
                  AND p.created_at < now() - interval '30 days')
            ) AS deferred
            FROM candidate_ids p
            LEFT JOIN app_healthmetricreview r
              ON r.kind='unused_person' AND r.subject=p.id::text
              AND (r.reason<>'tmdb_no_eligible_catalog_credit'
                   OR r.reviewed_at >= now()-interval '30 days')
          )
          {final_selection}
        """)
        if store:
            execute("DROP TABLE health_crew_roots, health_episode_roots")
            if scope is not None:
                execute("DROP TABLE health_scope_aliases")
            return None
        value, excluded = cursor.fetchone()
        execute("DROP TABLE health_crew_roots, health_episode_roots")
        if scope is not None:
            execute("DROP TABLE health_scope_aliases")
    return (value or []) if audit_ids else {'value': value, 'excluded': excluded}


DIRECTOR_GROUPS = """
    WITH candidates AS MATERIALIZED (
      SELECT c.show_id, lower(btrim(p.name)) AS name
      FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
      WHERE (c.profession=ANY(%s) OR c.en_profession=ANY(%s))
        AND nullif(btrim(p.name),'') IS NOT NULL
        {scope}
      GROUP BY c.show_id, lower(btrim(p.name)) HAVING count(DISTINCT coalesce(p.master_person_id,p.id))>1
    )
    SELECT g.show_id,g.name,e.people,e.auto_deferred,md5(jsonb_build_array(g.show_id,g.name)::text) AS subject,
      e.fingerprint
    FROM candidates g CROSS JOIN LATERAL (
      SELECT array_agg(DISTINCT p.id ORDER BY p.id) AS people,
        (count(DISTINCT p.id)=count(DISTINCT coalesce(p.master_person_id,p.id))
         AND count(DISTINCT p.kinopoisk_person_id)=
             count(DISTINCT CASE WHEN p.kinopoisk_person_id IS NOT NULL THEN p.id END)
         AND count(DISTINCT nullif(p.kp_photo_url,''))=
             count(DISTINCT CASE WHEN nullif(p.kp_photo_url,'') IS NOT NULL THEN p.id END)
         AND (count(DISTINCT p.tmdb_id)=count(DISTINCT p.id)
           OR count(DISTINCT p.kinopoisk_person_id)=count(DISTINCT p.id))
        ) AS auto_deferred,
        md5(string_agg(DISTINCT jsonb_build_array(p.id,p.master_person_id,p.tmdb_id,
        p.kinopoisk_person_id,p.kp_photo_url,p.tmdb_photo_url)::text,'|' ORDER BY
        jsonb_build_array(p.id,p.master_person_id,p.tmdb_id,p.kinopoisk_person_id,
                          p.kp_photo_url,p.tmdb_photo_url)::text)) AS fingerprint
      FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
      WHERE c.show_id=g.show_id AND lower(btrim(p.name))=g.name
        AND (c.profession=ANY(%s) OR c.en_profession=ANY(%s))
    ) e
"""

SERIES_GROUPS = """
    WITH candidates AS MATERIALIZED (
      SELECT lower(trim(title)) AS title,lower(trim(original_title)) AS original,type,year,
             array_agg(id ORDER BY id) AS ids,
             (count(DISTINCT imdb_id)=count(*) AND count(*)>1
              AND count(DISTINCT tmdb_id)=count(*) AND count(DISTINCT tmdb_id)>1) AS auto_deferred
      FROM app_show WHERE type=ANY(%s) AND NOT ignore_collision AND NOT is_3d
        AND (kinopub_id IS NOT NULL OR tmdb_id IS NOT NULL) AND year IS NOT NULL
        AND length(trim(title))>0 AND length(trim(original_title))>0
        {scope}
      GROUP BY 1,2,3,4 HAVING bool_or(kinopub_id IS NOT NULL)
        AND bool_or(kinopub_id IS NULL AND tmdb_id IS NOT NULL)
    )
    SELECT g.ids,g.auto_deferred,md5(jsonb_build_array(g.title,g.original,g.type,g.year)::text) AS subject,
      (SELECT md5(string_agg(jsonb_build_array(s.id,s.kinopub_id,s.tmdb_id,s.imdb_id,
         s.title,s.original_title,s.year)::text,'|' ORDER BY s.id))
       FROM app_show s WHERE s.id=ANY(g.ids)) AS fingerprint
    FROM candidates g
"""


def director_groups(show_ids=None):
    roles = list(DIRECTOR_ROLES)
    scope = 'AND c.show_id=ANY(%s)' if show_ids is not None else ''
    params = [roles, roles] + ([list(show_ids)] if show_ids is not None else []) + [roles, roles]
    return DIRECTOR_GROUPS.format(scope=scope), params


def staged_director_counts(*, audit_rows=False):
    """Build a fresh, transaction-local set of candidate keys before reviewing."""
    roles = list(DIRECTOR_ROLES)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("""
          CREATE TEMP TABLE health_director_source ON COMMIT DROP AS
          SELECT show_id, person_id FROM app_showcrew
          WHERE profession=ANY(%s) OR en_profession=ANY(%s)
        """, [roles, roles])
        cursor.execute("CREATE INDEX ON health_director_source (show_id, person_id)")
        cursor.execute("ANALYZE health_director_source")
        cursor.execute("""
          CREATE TEMP TABLE health_director_candidates ON COMMIT DROP AS
          SELECT c.show_id, lower(btrim(p.name)) AS name
          FROM health_director_source c JOIN app_person p ON p.id=c.person_id
          WHERE nullif(btrim(p.name),'') IS NOT NULL
          GROUP BY c.show_id, lower(btrim(p.name))
          HAVING count(DISTINCT coalesce(p.master_person_id,p.id))>1
        """)
        cursor.execute("ANALYZE health_director_candidates")
        # Reuse the identity/fingerprint logic with the freshly staged keys.
        details = DIRECTOR_GROUPS[DIRECTOR_GROUPS.index('    SELECT g.show_id'):]
        details = details.replace('FROM candidates g', 'FROM health_director_candidates g')
        # Reuse the same filtered credits for each candidate's fingerprint.
        details = details.replace('FROM app_showcrew c', 'FROM health_director_source c')
        details = details.replace('AND (c.profession=ANY(%s) OR c.en_profession=ANY(%s))', '')

        if audit_rows:
            cursor.execute(f"""
              SELECT g.show_id,g.name,g.people FROM ({details}) g
              LEFT JOIN app_healthmetricreview r
                ON r.kind='director' AND r.subject=g.subject AND r.fingerprint=g.fingerprint
              WHERE r.id IS NULL AND NOT g.auto_deferred
            """)
            counts = cursor.fetchall()
        else:
            counts = reviewed_group_counts('director', details, [])
        cursor.execute("DROP TABLE health_director_candidates, health_director_source")
        return counts


def series_groups(show_ids=None):
    scope = """AND (lower(trim(title)),lower(trim(original_title)),type,year) IN
        (SELECT lower(trim(title)),lower(trim(original_title)),type,year
         FROM app_show WHERE id=ANY(%s))""" if show_ids is not None else ''
    params = [list(SERIES_TYPES)] + ([list(show_ids)] if show_ids is not None else [])
    return SERIES_GROUPS.format(scope=scope), params


def reviewed_group_counts(kind, sql, params):
    # Each call executes its own current source query. Reviews only apply to the
    # exact identity fingerprint that was examined.
    with connection.cursor() as cursor:
        cursor.execute(f"""
          SELECT count(*) FILTER (WHERE r.id IS NULL AND NOT g.auto_deferred),
                 count(*) FILTER (WHERE r.id IS NOT NULL OR g.auto_deferred)
          FROM ({sql}) g LEFT JOIN app_healthmetricreview r
            ON r.kind=%s AND r.subject=g.subject AND r.fingerprint=g.fingerprint
        """, [*params, kind])
        actionable, excluded = cursor.fetchone()
    return {'value': actionable, 'excluded': excluded}

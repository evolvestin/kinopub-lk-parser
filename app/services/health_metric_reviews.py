"""Fresh candidate queries with scoped, invalidatable review decisions."""

from django.db import connection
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


DIRECTOR_GROUPS = """
    WITH candidates AS MATERIALIZED (
      SELECT c.show_id, lower(btrim(p.name)) AS name, array_agg(DISTINCT p.id ORDER BY p.id) AS people,
        (count(DISTINCT p.id)=count(DISTINCT coalesce(p.master_person_id,p.id))
         AND count(DISTINCT p.kinopoisk_person_id)=
             count(DISTINCT CASE WHEN p.kinopoisk_person_id IS NOT NULL THEN p.id END)
         AND count(DISTINCT nullif(p.kp_photo_url,''))=
             count(DISTINCT CASE WHEN nullif(p.kp_photo_url,'') IS NOT NULL THEN p.id END)
         AND (count(DISTINCT p.tmdb_id)=count(DISTINCT p.id)
           OR (count(DISTINCT p.kinopoisk_person_id)=count(DISTINCT p.id)
               AND count(DISTINCT nullif(p.kp_photo_url,''))=count(DISTINCT p.id)))
        ) AS auto_deferred
      FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
      WHERE (c.profession=ANY(%s) OR c.en_profession=ANY(%s))
        AND nullif(btrim(p.name),'') IS NOT NULL
        {scope}
      GROUP BY c.show_id, lower(btrim(p.name)) HAVING count(DISTINCT coalesce(p.master_person_id,p.id))>1
    )
    SELECT g.show_id,g.name,g.people,g.auto_deferred,md5(jsonb_build_array(g.show_id,g.name)::text) AS subject,
      (SELECT md5(string_agg(DISTINCT jsonb_build_array(p.id,p.master_person_id,p.tmdb_id,
        p.kinopoisk_person_id,p.kp_photo_url,p.tmdb_photo_url)::text,'|' ORDER BY
        jsonb_build_array(p.id,p.master_person_id,p.tmdb_id,p.kinopoisk_person_id,
                          p.kp_photo_url,p.tmdb_photo_url)::text))
       FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
       WHERE c.show_id=g.show_id AND lower(btrim(p.name))=g.name
         AND (c.profession=ANY(%s) OR c.en_profession=ANY(%s))) AS fingerprint
    FROM candidates g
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

"""Incremental health groups for series titles and KP photo URLs."""
from django.db import connection, transaction


def refresh_remaining_groups(batch_size=1000):
    from app.services.health_metric_reviews import series_groups
    from app.models import PersonPhotoMetricState

    # Called under the health refresh advisory lock. Delete only work captured
    # before reading the source so concurrent writes remain queued.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL max_parallel_workers_per_gather=0")
        cursor.execute("SET LOCAL jit=off")
        cursor.execute("SET LOCAL work_mem='32MB'")
        cursor.execute("SET LOCAL statement_timeout='900s'")
        cursor.execute("SELECT id,subject,title,original,type,year FROM app_health_series_dirty ORDER BY id LIMIT %s", [batch_size])
        work = cursor.fetchall()
        cursor.execute("SELECT 1 FROM app_health_metric_aggregate WHERE metric='series_groups_ready'")
        ready = cursor.fetchone() is not None
        full = not ready or any(row[1] == '' for row in work)
        if full:
            cursor.execute("DELETE FROM app_health_series_summary")
        elif work:
            subjects = list({row[1] for row in work})
            cursor.execute("CREATE TEMP TABLE health_series_keys ON COMMIT DROP AS SELECT DISTINCT title,original,type,year FROM app_health_series_dirty WHERE id=ANY(%s) AND title IS NOT NULL", [[row[0] for row in work]])
            cursor.execute("INSERT INTO health_series_keys SELECT title,original,type,year FROM app_health_series_summary WHERE subject=ANY(%s)", [subjects])
            cursor.execute("DELETE FROM app_health_series_summary WHERE subject=ANY(%s)", [subjects])
        if full or work:
            sql, params = series_groups()
            if not full:
                sql = sql.replace("FROM app_show WHERE type=ANY", """FROM app_show WHERE
                    (lower(trim(title)),lower(trim(original_title)),type,year) IN
                    (SELECT title,original,type,year FROM health_series_keys) AND type=ANY""", 1)
                cursor.execute("SET LOCAL enable_seqscan=off")
            cursor.execute(f"""
                INSERT INTO app_health_series_summary(subject,title,original,type,year,value,excluded)
                SELECT g.subject,lower(trim(s.title)),lower(trim(s.original_title)),s.type,s.year,
                  count(*) FILTER (WHERE r.id IS NULL AND NOT g.auto_deferred)::bigint,
                  count(*) FILTER (WHERE r.id IS NOT NULL OR g.auto_deferred)::bigint
                FROM ({sql}) g JOIN app_show s ON s.id=g.ids[1]
                LEFT JOIN app_healthmetricreview r ON r.kind='series' AND r.subject=g.subject AND r.fingerprint=g.fingerprint
                GROUP BY g.subject,s.title,s.original_title,s.type,s.year
                ON CONFLICT(subject) DO UPDATE SET value=EXCLUDED.value,excluded=EXCLUDED.excluded
            """, params)
            if not full:
                cursor.execute("SET LOCAL enable_seqscan=on")
                cursor.execute("DROP TABLE health_series_keys")
            cursor.execute("DELETE FROM app_health_series_dirty WHERE id=ANY(%s)", [[row[0] for row in work]])
            cursor.execute("""
                INSERT INTO app_health_metric_aggregate(metric,value,excluded)
                SELECT 'series_candidates',coalesce(sum(value),0),coalesce(sum(excluded),0)
                FROM app_health_series_summary
                ON CONFLICT(metric) DO UPDATE SET value=EXCLUDED.value,excluded=EXCLUDED.excluded,updated_at=now()
            """)
            cursor.execute("""
                INSERT INTO app_health_metric_aggregate(metric,value,excluded)
                VALUES ('series_groups_ready',1,0) ON CONFLICT DO NOTHING
            """)

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL max_parallel_workers_per_gather=0")
        cursor.execute("SET LOCAL jit=off")
        cursor.execute("SET LOCAL work_mem='32MB'")
        cursor.execute("SET LOCAL statement_timeout='900s'")
        cursor.execute("SELECT id,url FROM app_health_kp_photo_dirty ORDER BY id LIMIT %s", [batch_size])
        work = cursor.fetchall()
        cursor.execute("SELECT 1 FROM app_health_metric_aggregate WHERE metric='kp_photo_groups'")
        full = cursor.fetchone() is None or any(row[1] == '' for row in work)
        if full:
            cursor.execute("DELETE FROM app_health_kp_photo_group")
            cursor.execute("""
                INSERT INTO app_health_kp_photo_group(url)
                SELECT kp_photo_url FROM app_person
                WHERE master_person_id IS NULL AND kp_photo_url>''
                GROUP BY kp_photo_url HAVING count(*)>1
            """)
        elif work:
            urls = list({row[1] for row in work})
            cursor.execute("DELETE FROM app_health_kp_photo_group WHERE url=ANY(%s)", [urls])
            cursor.execute("""
                INSERT INTO app_health_kp_photo_group(url)
                SELECT kp_photo_url FROM app_person
                WHERE master_person_id IS NULL AND kp_photo_url>'' AND kp_photo_url=ANY(%s)
                GROUP BY kp_photo_url HAVING count(*)>1
            """, [urls])
        if full or work:
            cursor.execute("""
                INSERT INTO app_health_metric_aggregate(metric,value,excluded)
                SELECT 'kp_photo_groups',count(*),0 FROM app_health_kp_photo_group
                ON CONFLICT(metric) DO UPDATE SET value=EXCLUDED.value,updated_at=now()
            """)
            cursor.execute("DELETE FROM app_health_kp_photo_dirty WHERE id=ANY(%s)", [[row[0] for row in work]])
    from shared.constants import SERIES_TYPES
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL max_parallel_workers_per_gather=0")
        cursor.execute("SET LOCAL jit=off")
        cursor.execute("SET LOCAL work_mem='32MB'")
        cursor.execute("SET LOCAL statement_timeout='900s'")
        cursor.execute("SELECT id,tmdb_id FROM app_health_series_tmdb_dirty ORDER BY id LIMIT %s", [batch_size])
        work = cursor.fetchall()
        cursor.execute("SELECT 1 FROM app_health_metric_aggregate WHERE metric='series_tmdb_groups'")
        full = cursor.fetchone() is None or any(row[1] == 0 for row in work)
        if full or work:
            ids = list({row[1] for row in work})
            if full:
                cursor.execute("DELETE FROM app_health_series_tmdb_group")
            else:
                cursor.execute("DELETE FROM app_health_series_tmdb_group WHERE tmdb_id=ANY(%s)", [ids])
                cursor.execute("SET LOCAL enable_seqscan=off")
            direct_scope = "" if full else "AND tmdb_id=ANY(%s)"
            link_scope = "" if full else "AND l.tmdb_id=ANY(%s)"
            params = [list(SERIES_TYPES)] + ([] if full else [ids]) + [list(SERIES_TYPES)] + ([] if full else [ids])
            cursor.execute(f"""
                INSERT INTO app_health_series_tmdb_group(tmdb_id)
                WITH identities AS (
                  SELECT id AS show_id,tmdb_id FROM app_show
                  WHERE type=ANY(%s) AND tmdb_id IS NOT NULL {direct_scope}
                  UNION
                  SELECT s.id,l.tmdb_id FROM app_show s JOIN app_seriestmdblink l ON l.show_id=s.id
                  WHERE s.type=ANY(%s) AND l.title_verified {link_scope}
                )
                SELECT tmdb_id FROM identities GROUP BY tmdb_id HAVING count(*)>1
            """, params)
            if not full:
                cursor.execute("SET LOCAL enable_seqscan=on")
            cursor.execute("""
                INSERT INTO app_health_metric_aggregate(metric,value,excluded)
                SELECT 'series_tmdb_groups',count(*),0 FROM app_health_series_tmdb_group
                ON CONFLICT(metric) DO UPDATE SET value=EXCLUDED.value,updated_at=now()
            """)
            cursor.execute("DELETE FROM app_health_series_tmdb_dirty WHERE id=ANY(%s)", [[row[0] for row in work]])
    from app.models import PersonPhotoGroupDirty
    if PersonPhotoGroupDirty.objects.exists():
        return False
    with connection.cursor() as cursor:
        cursor.execute("""SELECT EXISTS(SELECT 1 FROM app_health_series_dirty)
          OR EXISTS(SELECT 1 FROM app_health_kp_photo_dirty)
          OR EXISTS(SELECT 1 FROM app_health_series_tmdb_dirty)""")
        return not cursor.fetchone()[0]


def series_candidates():
    from app.services.health_metric_aggregates import read_health_metric
    return read_health_metric('series_candidates', 'series_duplicate_candidates')


def duplicate_photos():
    from app.models import PersonPhotoMetricState
    from app.services.health_metric_aggregates import read_health_metric
    state = PersonPhotoMetricState.objects.filter(id=1, ready=True).values('tmdb_duplicate_groups').first()
    if state is None:
        raise RuntimeError('Photo aggregates are not initialized')
    kp = read_health_metric('kp_photo_groups', 'kp')[0]['value']
    return sorted([{'name':'TMDB дубликаты','value':state['tmdb_duplicate_groups']},
                   {'name':'KP дубликаты','value':kp}], key=lambda row: row['value'], reverse=True)


def shared_series_tmdb_ids():
    from app.services.health_metric_aggregates import read_health_metric
    return read_health_metric('series_tmdb_groups', 'shared_series_tmdb_ids')

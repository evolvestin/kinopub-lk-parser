"""Persist exact health counts outside HTTP requests."""
from django.db import connection


def _refresh_director_summaries(cursor):
    from app.services.health_metric_reviews import director_groups
    from shared.constants import DIRECTOR_ROLES

    cursor.execute("SELECT id,show_id FROM app_health_director_dirty ORDER BY id LIMIT 2000")
    work = cursor.fetchall()
    if not work:
        return
    ids = {row[1] for row in work}
    full = 0 in ids
    roles = list(DIRECTOR_ROLES)
    if full:
        cursor.execute("DELETE FROM app_health_director_summary")
        batches = [None]
    else:
        ids = list(ids)
        batches = [ids[start:start+1000] for start in range(0, len(ids), 1000)]
    for batch in batches:
        if batch is not None:
            cursor.execute("DELETE FROM app_health_director_summary WHERE show_id=ANY(%s)", [batch])
            # Small dirty-key batches must use the show_id index.
            cursor.execute("SET LOCAL enable_seqscan=off")
        scope = "" if batch is None else "AND c.show_id=ANY(%s)"
        params = [roles, roles] + ([] if batch is None else [batch])
        cursor.execute(f"""
            INSERT INTO app_health_director_summary(show_id,links,candidates,excluded)
            SELECT show_id,count(*),0,0 FROM (
              SELECT c.show_id,coalesce(p.master_person_id,c.canonical_person_id,p.id)
              FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
              WHERE (c.profession=ANY(%s) OR c.en_profession=ANY(%s)) {scope}
              GROUP BY 1,2 HAVING count(DISTINCT c.person_id)>1
            ) groups GROUP BY show_id
        """, params)
        sql, params = director_groups(batch)
        cursor.execute(f"""
            INSERT INTO app_health_director_summary(show_id,links,candidates,excluded)
            SELECT g.show_id,0,
              count(*) FILTER (WHERE r.id IS NULL AND NOT g.auto_deferred),
              count(*) FILTER (WHERE r.id IS NOT NULL OR g.auto_deferred)
            FROM ({sql}) g LEFT JOIN app_healthmetricreview r
              ON r.kind='director' AND r.subject=g.subject AND r.fingerprint=g.fingerprint
            GROUP BY g.show_id
            ON CONFLICT(show_id) DO UPDATE SET candidates=EXCLUDED.candidates,excluded=EXCLUDED.excluded
        """, params)
        if batch is not None:
            cursor.execute("SET LOCAL enable_seqscan=on")
    cursor.execute("DELETE FROM app_health_director_dirty WHERE id=ANY(%s)", [[row[0] for row in work]])
    cursor.execute("SELECT coalesce(sum(links),0),coalesce(sum(candidates),0),coalesce(sum(excluded),0) FROM app_health_director_summary")
    links, candidates, excluded = cursor.fetchone()
    for key, value, omitted in [('director_links',links,0),('director_candidates',candidates,excluded)]:
        cursor.execute("""
            INSERT INTO app_health_metric_aggregate(metric,value,excluded)
            VALUES (%s,%s,%s) ON CONFLICT(metric) DO UPDATE SET
              value=EXCLUDED.value,excluded=EXCLUDED.excluded,updated_at=now()
        """, [key,value,omitted])


def refresh_health_metric_aggregates():
    from app.services.metrics import calculate_unused_persons_metric
    from django.db import transaction

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(726391, 150)")
        if not cursor.fetchone()[0]:
            return False
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL max_parallel_workers_per_gather=0")
            cursor.execute("SET LOCAL jit=off")
            cursor.execute("SET LOCAL work_mem='32MB'")
            cursor.execute("SET LOCAL statement_timeout='900s'")
            cursor.execute("SELECT EXISTS(SELECT 1 FROM app_health_metric_dirty)")
            if cursor.fetchone()[0]:
                cursor.execute("""
                    INSERT INTO app_health_director_dirty(transaction_id,show_id)
                    VALUES(txid_current(),0) ON CONFLICT DO NOTHING
                """)
            _refresh_director_summaries(cursor)
        from app.services.health_metric_reviews import unused_review_counts
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL max_parallel_workers_per_gather=0")
            cursor.execute("SET LOCAL jit=off")
            cursor.execute("SET LOCAL work_mem='32MB'")
            cursor.execute("SET LOCAL statement_timeout='900s'")
            cursor.execute("SELECT id FROM app_health_metric_dirty ORDER BY id LIMIT 2000")
            dirty_ids = [row[0] for row in cursor.fetchall()]
            cursor.execute("SELECT id,person_id FROM app_health_person_dirty ORDER BY id LIMIT 2000")
            person_work = cursor.fetchall()
            cursor.execute("SELECT updated_at FROM app_health_metric_aggregate WHERE metric='unused_expiry_watermark'")
            watermark = cursor.fetchone()
            cursor.execute("SELECT count(*) FROM app_health_metric_aggregate WHERE metric='unused_persons'")
            full = bool(dirty_ids) or watermark is None or cursor.fetchone()[0] == 0
            expired = []
            if not full:
                cursor.execute("""
                    SELECT id FROM app_person
                    WHERE master_person_id IS NULL AND created_at >= %s::timestamptz - interval '30 days'
                      AND created_at < now() - interval '30 days'
                    UNION
                    SELECT subject::bigint FROM app_healthmetricreview
                    WHERE kind='unused_person' AND reason='tmdb_no_eligible_catalog_credit'
                      AND subject ~ '^[0-9]+$' AND reviewed_at >= %s::timestamptz - interval '30 days'
                      AND reviewed_at < now() - interval '30 days'
                """, [watermark[0], watermark[0]])
                expired = [row[0] for row in cursor.fetchall()]
            if full:
                cursor.execute("DELETE FROM app_health_unused_summary")
                unused_review_counts(store=True)
            elif person_work or expired:
                ids = list({row[1] for row in person_work} | set(expired))
                cursor.execute("DELETE FROM app_health_unused_summary WHERE person_id=ANY(%s)", [ids])
                unused_review_counts(scope=ids, store=True)
            if full or person_work or expired:
                cursor.execute("SELECT coalesce(sum(value),0),coalesce(sum(excluded),0) FROM app_health_unused_summary")
                value, excluded = cursor.fetchone()
                cursor.execute("""
                    INSERT INTO app_health_metric_aggregate(metric,value,excluded)
                    VALUES ('unused_persons',%s,%s) ON CONFLICT(metric) DO UPDATE SET
                      value=EXCLUDED.value,excluded=EXCLUDED.excluded,updated_at=now()
                """, [value, excluded])
            cursor.execute("""
                INSERT INTO app_health_metric_aggregate(metric,value,excluded,updated_at)
                VALUES ('unused_expiry_watermark',0,0,now()) ON CONFLICT(metric)
                DO UPDATE SET updated_at=EXCLUDED.updated_at
            """)
            cursor.execute("DELETE FROM app_health_metric_dirty WHERE id=ANY(%s)", [dirty_ids])
            cursor.execute("DELETE FROM app_health_person_dirty WHERE id=ANY(%s)", [[row[0] for row in person_work]])
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL max_parallel_workers_per_gather=0")
            cursor.execute("SET LOCAL jit=off")
            cursor.execute("SET LOCAL work_mem='32MB'")
            cursor.execute("SET LOCAL statement_timeout='900s'")
            cursor.execute("SELECT id,kp_id FROM app_health_kp_dirty ORDER BY id LIMIT 2000")
            work = cursor.fetchall()
            cursor.execute("SELECT count(*) FROM app_health_metric_aggregate WHERE metric='kp_person_ids'")
            initialized = cursor.fetchone()[0] == 1
            if dirty_ids or not initialized:
                cursor.execute("DELETE FROM app_health_kp_duplicates")
                cursor.execute("""
                    INSERT INTO app_health_kp_duplicates(kp_id)
                    SELECT kinopoisk_person_id FROM app_person
                    WHERE master_person_id IS NULL AND kinopoisk_person_id IS NOT NULL
                    GROUP BY kinopoisk_person_id HAVING count(*)>1
                """)
            elif work:
                ids = list({row[1] for row in work})
                cursor.execute("DELETE FROM app_health_kp_duplicates WHERE kp_id=ANY(%s)", [ids])
                cursor.execute("""
                    INSERT INTO app_health_kp_duplicates(kp_id)
                    SELECT kinopoisk_person_id FROM app_person
                    WHERE master_person_id IS NULL AND kinopoisk_person_id=ANY(%s)
                    GROUP BY kinopoisk_person_id HAVING count(*)>1
                """, [ids])
            if dirty_ids or work or not initialized:
                cursor.execute("""
                    INSERT INTO app_health_metric_aggregate(metric,value,excluded)
                    SELECT 'kp_person_ids',count(*),0 FROM app_health_kp_duplicates
                    ON CONFLICT(metric) DO UPDATE SET value=EXCLUDED.value,updated_at=now()
                """)
            cursor.execute("DELETE FROM app_health_kp_dirty WHERE id=ANY(%s)", [[row[0] for row in work]])
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT EXISTS(SELECT 1 FROM app_health_director_dirty)
                  OR EXISTS(SELECT 1 FROM app_health_person_dirty)
                  OR EXISTS(SELECT 1 FROM app_health_kp_dirty)
                  OR EXISTS(SELECT 1 FROM app_health_metric_dirty)
            """)
            return not cursor.fetchone()[0]
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(726391, 150)")


def read_health_metric(key, name):
    with connection.cursor() as cursor:
        cursor.execute("SELECT value,excluded FROM app_health_metric_aggregate WHERE metric=%s", [key])
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError("Health metric aggregate is not initialized")
    return [{'name': name, 'value': row[0], 'excluded': row[1]}]


def director_links():
    return read_health_metric('director_links', 'director_links')


def director_candidates():
    return read_health_metric('director_candidates', 'director_candidates')


def kp_person_ids():
    return read_health_metric('kp_person_ids', 'kp_person_ids')


def unused_persons():
    return read_health_metric('unused_persons', 'Без ролей')

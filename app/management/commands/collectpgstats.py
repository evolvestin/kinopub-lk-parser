import logging

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection, transaction
from django.utils import timezone
from redis import Redis

from app.models import PostgresLoadSample, PostgresQuerySample, PostgresQueryStatState
from shared.constants import RedisQueue

logger = logging.getLogger(__name__)

COUNTER_FIELDS = {
    'calls': int,
    'total_exec_time': float,
    'rows': int,
    'shared_blks_hit': int,
    'shared_blks_read': int,
    'temp_blks_read': int,
    'temp_blks_written': int,
    'wal_bytes': int,
}


def collect_query_samples(sampled_at):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT s.dbid, s.userid, s.queryid, s.toplevel,
                   d.datname, r.rolname,
                   s.calls, s.total_exec_time, s.rows,
                   s.shared_blks_hit, s.shared_blks_read,
                   s.temp_blks_read, s.temp_blks_written, s.wal_bytes
              FROM pg_stat_statements AS s
              LEFT JOIN pg_database AS d ON d.oid = s.dbid
              LEFT JOIN pg_roles AS r ON r.oid = s.userid
             WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
            """
        )
        records = cursor.fetchall()

    if not records:
        return 0

    identities = [(row[0], row[1], row[2], row[3]) for row in records]
    previous = {
        (database_oid, user_oid, query_id, is_toplevel): counters
        for database_oid, user_oid, query_id, is_toplevel, counters in (
            PostgresQueryStatState.objects.filter(
                database_oid__in={identity[0] for identity in identities}
            ).values_list(
                'database_oid', 'user_oid', 'query_id', 'is_toplevel', 'counters'
            )
        )
    }

    current_records = []
    changed_identities = []
    for row in records:
        db_oid, user_oid, query_id, is_toplevel = row[:4]
        current = {
            key: cast(value)
            for key, cast, value in zip(COUNTER_FIELDS, COUNTER_FIELDS.values(), row[6:])
        }
        identity = (db_oid, user_oid, query_id, is_toplevel)
        old = previous.get(identity)
        if old is None or old != current:
            changed_identities.append(identity)
        current_records.append((identity, row[4], row[5], current, old))

    # Query text dominates the sampler's memory footprint: the production
    # pg_stat_statements set is over 100 MB. Fetch it only for identities whose
    # counters changed since the preceding sample.
    query_texts = {}
    if changed_identities:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT s.dbid, s.userid, s.queryid, s.toplevel, s.query
                  FROM pg_stat_statements AS s
                  JOIN unnest(%s::oid[], %s::oid[], %s::bigint[], %s::boolean[])
                       AS wanted(dbid, userid, queryid, toplevel)
                    USING (dbid, userid, queryid, toplevel)
                """,
                [
                    [identity[0] for identity in changed_identities],
                    [identity[1] for identity in changed_identities],
                    [identity[2] for identity in changed_identities],
                    [identity[3] for identity in changed_identities],
                ],
            )
            query_texts = {
                (row[0], row[1], row[2], row[3]): row[4]
                for row in cursor.fetchall()
            }

    states = []
    samples = []
    for identity, database_name, user_name, current, old in current_records:
        db_oid, user_oid, query_id, is_toplevel = identity
        query = query_texts.get(identity, '')
        if old is None or old != current:
            states.append(
                PostgresQueryStatState(
                    database_oid=db_oid,
                    user_oid=user_oid,
                    query_id=query_id,
                    is_toplevel=is_toplevel,
                    query=query,
                    counters=current,
                    observed_at=sampled_at,
                )
            )
        if old is None:
            continue
        delta = {
            key: current[key] - old.get(key, 0)
            for key in COUNTER_FIELDS
        }
        # A lower cumulative value means pg_stat_statements was reset or the
        # entry was recreated. Treat the current counters as this interval.
        delta = {
            key: (current[key] if value < 0 else value)
            for key, value in delta.items()
        }
        if not any(delta.values()):
            continue
        samples.append(
            PostgresQuerySample(
                sampled_at=sampled_at,
                database_name=database_name or str(db_oid),
                user_name=user_name or str(user_oid),
                query_id=query_id,
                is_toplevel=is_toplevel,
                query=query,
                calls=delta['calls'],
                execution_time_ms=delta['total_exec_time'],
                rows=delta['rows'],
                shared_blks_hit=delta['shared_blks_hit'],
                shared_blks_read=delta['shared_blks_read'],
                temp_blks_read=delta['temp_blks_read'],
                temp_blks_written=delta['temp_blks_written'],
                wal_bytes=delta['wal_bytes'],
            )
        )

    with transaction.atomic():
        if states:
            PostgresQueryStatState.objects.bulk_create(
                states,
                batch_size=1000,
                update_conflicts=True,
                unique_fields=('database_oid', 'user_oid', 'query_id', 'is_toplevel'),
                # Existing query text is stable for a pg_stat_statements query ID.
                # Do not rewrite its large TOAST value on every sample.
                update_fields=('counters', 'observed_at'),
            )
        if samples:
            PostgresQuerySample.objects.bulk_create(samples, batch_size=1000)
    return len(samples)


def collect_load_sample(sampled_at):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT d.numbackends, d.xact_commit, d.xact_rollback,
                   d.blks_read, d.blks_hit, d.tup_returned, d.tup_fetched,
                   d.tup_inserted, d.tup_updated, d.tup_deleted,
                   d.temp_files, d.temp_bytes, d.deadlocks,
                   pg_database_size(current_database()),
                   (SELECT setting::integer FROM pg_settings WHERE name = 'max_connections'),
                   (SELECT count(*) FROM pg_stat_activity
                     WHERE datname = current_database() AND state = 'active'),
                   (SELECT count(*) FROM pg_stat_activity
                     WHERE datname = current_database() AND state = 'idle'),
                   (SELECT count(*) FROM pg_stat_activity
                     WHERE datname = current_database() AND state = 'active'
                       AND wait_event IS NOT NULL)
              FROM pg_stat_database AS d
             WHERE d.datname = current_database()
            """
        )
        row = cursor.fetchone()

    if row is None:
        return
    metrics = dict(
        zip(
            (
                'connections', 'transactions_committed', 'transactions_rolled_back',
                'blocks_read_from_disk', 'blocks_hit_in_cache', 'tuples_returned',
                'tuples_fetched', 'tuples_inserted', 'tuples_updated', 'tuples_deleted',
                'temp_files', 'temp_bytes', 'deadlocks', 'database_size_bytes',
                'max_connections', 'active_connections', 'idle_connections',
                'active_waiting_connections',
            ),
            row,
        )
    )
    denominator = metrics['blocks_hit_in_cache'] + metrics['blocks_read_from_disk']
    metrics['cache_hit_ratio'] = (
        metrics['blocks_hit_in_cache'] / denominator if denominator else None
    )

    redis_client = Redis.from_url(settings.CELERY_BROKER_URL, decode_responses=True)
    try:
        info = redis_client.info()
        metrics.update(
            {
                'redis_available': True,
                'redis_connected_clients': info.get('connected_clients'),
                'redis_blocked_clients': info.get('blocked_clients'),
                'redis_used_memory_bytes': info.get('used_memory'),
                'redis_commands_processed': info.get('total_commands_processed'),
                'redis_ops_per_second': info.get('instantaneous_ops_per_sec'),
                'redis_keyspace_hits': info.get('keyspace_hits'),
                'redis_keyspace_misses': info.get('keyspace_misses'),
                'queue_update_details': redis_client.scard(RedisQueue.UPDATE_DETAILS),
                'queue_update_durations': redis_client.scard(RedisQueue.UPDATE_DURATIONS),
                'queue_priority_ratings_sync': redis_client.scard(RedisQueue.PRIORITY_RATINGS_SYNC),
                'queue_errors': redis_client.llen(RedisQueue.ERRORS),
                'celery_default_queue': redis_client.llen('celery'),
            }
        )
    except Exception:
        metrics['redis_available'] = False
        logger.exception('Could not collect Redis workload statistics.')
    finally:
        redis_client.close()

    PostgresLoadSample.objects.create(sampled_at=sampled_at, metrics=metrics)


class Command(BaseCommand):
    help = 'Persist one PostgreSQL query and database workload sample.'

    def handle(self, *args, **options):
        sampled_at = timezone.now()
        close_old_connections()
        query_count = collect_query_samples(sampled_at)
        collect_load_sample(sampled_at)
        self.stdout.write(
            f'{sampled_at.isoformat()}: saved {query_count} changed query samples.'
        )

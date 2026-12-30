import logging
import threading
import time
from datetime import timedelta

from django.db import close_old_connections
from django.utils import timezone

from app.management.base import LoggableBaseCommand
from app.services.strict_health_delivery import (
    alert_if_strict_health_report_is_stuck,
    run_strict_health_report_if_due,
)
from app.services.health_user_population import expire_inactive_health_users
from app.utils import update_heartbeat

logger = logging.getLogger(__name__)
HEARTBEAT_SERVICE = 'health-monitor'
HEALTH_METRIC_REFRESH_BATCH_SIZE = 2000
LAST_PG_STATS_CLEANUP_DATE = None


def _refresh_health_metric_aggregates():
    from app.services.person_metric_summary import refresh_dirty_person_metric_summaries
    from app.services.person_photo_metric_summary import refresh_dirty_person_photo_groups
    from app.services.show_metric_summary import refresh_dirty_show_metric_summaries

    close_old_connections()
    try:
        refresh_dirty_show_metric_summaries(
            batch_size=HEALTH_METRIC_REFRESH_BATCH_SIZE,
            max_rows=HEALTH_METRIC_REFRESH_BATCH_SIZE,
        )
        refresh_dirty_person_metric_summaries()
        refresh_dirty_person_photo_groups(batch_size=1000, max_rows=2000)
    except Exception:
        logger.exception('Could not refresh dirty health metric aggregates.')
    finally:
        close_old_connections()


def _expire_health_user_activity():
    close_old_connections()
    try:
        expire_inactive_health_users()
    except Exception:
        logger.exception('Could not expire inactive health user activity.')
    finally:
        close_old_connections()


def _collect_database_load():
    global LAST_PG_STATS_CLEANUP_DATE

    from app.management.commands.collectpgstats import (
        collect_load_sample,
        collect_query_samples,
    )

    close_old_connections()
    try:
        sampled_at = timezone.now()
        query_count = collect_query_samples(sampled_at)
        collect_load_sample(sampled_at)
        logger.info('Saved PostgreSQL workload sample (%s changed queries).', query_count)
        today = timezone.localdate()
        if today != LAST_PG_STATS_CLEANUP_DATE:
            from app.models import PostgresLoadSample, PostgresQuerySample, PostgresQueryStatState

            cutoff = timezone.now() - timedelta(days=30)
            PostgresQuerySample.objects.filter(sampled_at__lt=cutoff).delete()
            PostgresLoadSample.objects.filter(sampled_at__lt=cutoff).delete()
            PostgresQueryStatState.objects.filter(observed_at__lt=cutoff).delete()
            LAST_PG_STATS_CLEANUP_DATE = today
    except Exception:
        logger.exception('Could not collect PostgreSQL workload statistics.')
    finally:
        close_old_connections()


class Command(LoggableBaseCommand):
    help = 'Runs a lightweight background loop to send health reports at a specific time.'

    def handle(self, *args, **options):
        logging.info('Health monitor daemon started.')
        aggregate_refresh_thread = None
        activity_expiry_thread = None
        strict_report_thread = None
        pg_stats_thread = None
        last_strict_check_at = 0
        last_activity_expiry_at = 0
        last_pg_stats_at = 0

        while True:
            try:
                update_heartbeat(HEARTBEAT_SERVICE)
                now = timezone.now()
                alert_if_strict_health_report_is_stuck(now)

                if aggregate_refresh_thread is None or not aggregate_refresh_thread.is_alive():
                    aggregate_refresh_thread = threading.Thread(
                        target=_refresh_health_metric_aggregates,
                        daemon=True,
                        name='health-metric-aggregate-refresh',
                    )
                    aggregate_refresh_thread.start()

                if (
                    (activity_expiry_thread is None or not activity_expiry_thread.is_alive())
                    and time.monotonic() - last_activity_expiry_at >= 300
                ):
                    last_activity_expiry_at = time.monotonic()
                    activity_expiry_thread = threading.Thread(
                        target=_expire_health_user_activity,
                        daemon=True,
                        name='health-user-activity-expiry',
                    )
                    activity_expiry_thread.start()

                if (
                    (strict_report_thread is None or not strict_report_thread.is_alive())
                    and time.monotonic() - last_strict_check_at >= 300
                ):
                    last_strict_check_at = time.monotonic()
                    strict_report_thread = threading.Thread(
                        target=run_strict_health_report_if_due,
                        kwargs={'source': 'health-monitor'},
                        daemon=True,
                        name='daily-strict-health-report',
                    )
                    strict_report_thread.start()

                if (
                    (pg_stats_thread is None or not pg_stats_thread.is_alive())
                    and time.monotonic() - last_pg_stats_at >= 600
                ):
                    last_pg_stats_at = time.monotonic()
                    pg_stats_thread = threading.Thread(
                        target=_collect_database_load,
                        daemon=True,
                        name='postgres-stats-collector',
                    )
                    pg_stats_thread.start()

            except Exception as e:
                logging.error(f'Error in health daemon loop: {e}', exc_info=True)

            time.sleep(30)

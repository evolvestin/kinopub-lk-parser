import logging
import threading
import time

from django.core.management import call_command
from django.db import close_old_connections
from django.utils import timezone

from app.management.base import LoggableBaseCommand
from app.utils import update_heartbeat

logger = logging.getLogger(__name__)
HEARTBEAT_SERVICE = 'health-monitor'
HEALTH_METRIC_REFRESH_BATCH_SIZE = 20_000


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
        refresh_dirty_person_photo_groups()
    except Exception:
        logger.exception('Could not refresh dirty health metric aggregates.')
    finally:
        close_old_connections()


class Command(LoggableBaseCommand):
    help = 'Runs a lightweight background loop to send health reports at a specific time.'

    def handle(self, *args, **options):
        logging.info('Health monitor daemon started.')
        last_run_date = None
        aggregate_refresh_thread = None

        while True:
            try:
                update_heartbeat(HEARTBEAT_SERVICE)
                now = timezone.now()

                if aggregate_refresh_thread is None or not aggregate_refresh_thread.is_alive():
                    aggregate_refresh_thread = threading.Thread(
                        target=_refresh_health_metric_aggregates,
                        daemon=True,
                        name='health-metric-aggregate-refresh',
                    )
                    aggregate_refresh_thread.start()

                if now.hour == 15 and now.date() != last_run_date:
                    logging.info(
                        f'[{now.strftime("%Y-%m-%d %H:%M:%S")}] Triggering health report...'
                    )
                    threading.Thread(
                        target=call_command,
                        args=('sendhealthreport',),
                        kwargs={'mode': 'strict'},
                        daemon=True,
                    ).start()
                    last_run_date = now.date()

            except Exception as e:
                logging.error(f'Error in health daemon loop: {e}', exc_info=True)

            time.sleep(30)

import logging
import threading
import time

from django.core.management import call_command
from django.utils import timezone

from app.management.base import LoggableBaseCommand
from app.utils import update_heartbeat

logger = logging.getLogger(__name__)
HEARTBEAT_SERVICE = 'health-monitor'


class Command(LoggableBaseCommand):
    help = 'Runs a lightweight background loop to send health reports at a specific time.'

    def handle(self, *args, **options):
        logging.info('Health monitor daemon started.')
        last_run_date = None

        while True:
            try:
                update_heartbeat(HEARTBEAT_SERVICE)
                now = timezone.now()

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

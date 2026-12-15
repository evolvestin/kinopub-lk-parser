"""Gunicorn worker lifecycle settings for the Django web service."""

import os


max_requests = 300
max_requests_jitter = 100
graceful_timeout = 30
worker_tmp_dir = "/dev/shm"

_MAX_WORKER_RSS_MB = int(os.environ.get("GUNICORN_WORKER_MAX_RSS_MB", "700"))


def post_request(worker, req, environ, resp):
    """Gracefully recycle a worker after a response if its RSS grew too large."""
    try:
        with open("/proc/self/statm", encoding="ascii") as statm:
            resident_pages = int(statm.read().split()[1])
        rss_mb = resident_pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        worker.log.warning("Could not read worker RSS; request-count recycling remains active.")
        return

    if rss_mb >= _MAX_WORKER_RSS_MB:
        worker.log.warning(
            "Worker RSS reached %.0f MiB (threshold %d MiB); recycling after response.",
            rss_mb,
            _MAX_WORKER_RSS_MB,
        )
        # Gunicorn will stop this worker after its current response and start a
        # fresh worker. This avoids a hard container memory cap that can OOM-kill it.
        worker.alive = False

# Strict health report delivery

## Schedule and send path

The daily strict report is due at 15:00 UTC (18:00 Minsk time). The existing
`health-monitor` service runs the sender in a tracked background thread. It
posts directly to Telegram's HTTPS Bot API; it does not depend on the Telegram
bot service, the WebApp, or Celery workers to deliver the report.

The strict command treats delivery as successful only after Telegram returns
HTTP 200 with `ok: true`. It raises an error on missing credentials or a failed
delivery, so the scheduler cannot mark an unsent report as complete.

## Retries and failover

Delivery state is stored in `/data/strict-health-report-state.json`. It records
the last successful UTC date and the latest attempt. A failed attempt is
retried after five minutes. The daily window stays open after 15:00 UTC, so a
health-monitor restart later that day catches up instead of silently skipping
the report.

An exclusive lock file prevents duplicate report sends. The health monitor
alerts directly through Telegram's HTTPS API when delivery fails and retries
the report after five minutes. It also alerts if an attempt remains in progress
for more than 15 minutes. A lock left by a dead process is considered stale
after 90 minutes. Since `health-monitor` is a separate service, failure of the
bot, WebApp, workers, or database does not stop it from starting the report;
service checks in the report show which dependencies are unavailable.

## Limits of in-host monitoring

The health monitor cannot send an alert about its own complete failure. Docker
restarts its container if the process exits and its heartbeat healthcheck
exposes a stalled process. To receive a notification if `health-monitor`, the
Docker host, outbound networking, or Telegram's API is unavailable, an external
monitor outside this host is required.

## User counts in health JSON

`user_counts.telegram_bot.total` is the number of `ViewUser` accounts with a
Telegram ID. `user_counts.telegram_bot.active` counts accounts whose
`is_bot_active` flag is enabled; it means the bot can send to that account, not
that the person was active today. `user_counts.webapp.total` counts unique
users who have generated at least one WebApp analytics event. These values are
stored in a small aggregate row and updated when users or WebApp events change;
the health endpoint reads the aggregate instead of counting source rows.

The fast JSON response also includes `errors_24h_count` and
`site_activity_24h` (`sessions`, `pageviews`, and `average_active_seconds`).

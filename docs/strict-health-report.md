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
users who have generated at least one WebApp analytics event.

`user_counts.telegram_bot.active_24h` and `user_counts.webapp.active_24h` count
unique users with activity in the rolling 24-hour window. The bot count is
updated by the existing incoming-update registration request, and the WebApp
count is updated when analytics events are stored. Per-user activity rows and
the population aggregate are updated incrementally; the health monitor expires
stale activity rows every five minutes, and a report performs an indexed expiry
pass before reading the aggregate.

All these values are stored in aggregates. The fast and strict reports read
aggregate rows instead of counting source events at report time.

The fast JSON response also includes `errors_24h_count` and
`site_activity_24h` (`sessions`, `pageviews`, and `average_active_seconds`).

## Public health and analytics

The public health response includes catalogue analytics consumed by AssetHub. Preserve these metrics and their meanings. The HTTP handler must read a completed report and must never execute catalogue scans. Refresh the report in a background task, expose its age, and monitor refresh failures and duration.

The historical 20-minute TTL is a freshness setting, not an acceptable HTTP response or computation time. Investigate unexpectedly slow metrics using per-metric timings and PostgreSQL query plans. Avoid full catalogue scans where indexed or incrementally maintained data can provide equivalent results.

### Health metric aggregates

Fast health reads persisted counts for director links, same-name director
candidates, duplicate KP person IDs and unused people. A background refresh
rebuilds these counts when catalog changes have been recorded. Changes during a
refresh remain queued for the next run. Strict reports still query source data.
Director counts are stored per show. Unused-person counts are stored per
canonical person, and duplicate KP IDs are stored as groups. Triggers enqueue
affected keys; the background worker recomputes only those keys and publishes
the totals. Changes arriving during refresh remain queued. Time-based review
expiry is processed using a timestamp watermark. Initial bootstrap and catalog
truncation require a full rebuild. Director review changes also invalidate the
director summaries for a full rebuild.

### Series and photo groups

Public fast health maintains series candidate counts by normalized title,
original title, type and year. Shared series TMDB IDs use direct and verified
linked identities, with an index for dirty-ID lookups. Changes to reviews invalidate the matching
group. KP photo groups include all duplicate root-person URLs, including
resolved TMDB identities. TMDB photo counts use the existing unresolved-photo
summary. The worker processes at most 1,000 queued keys per run. Reports retain
the previous result while work remains queued. The health monitor limits
photo refresh batches to 2,000 keys per cycle. Initial bootstrap scans the
source tables once. Group refresh disables parallel query workers and limits
work_mem locally to 32 MB.

The metrics Celery worker is limited to one CPU in Compose. PostgreSQL runs
these refresh queries without parallel workers and with a per-operation work_mem
limit. Initial backfill can still scan the catalogue and should be monitored
for database I/O during deployment.

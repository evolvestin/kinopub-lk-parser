# Telegram WebApp analytics

The WebApp records `app_open`, screen navigation, interactive element clicks,
modal open/close time, API endpoint/method/status/duration, and active session
duration. Each event is associated server-side with the Telegram user resolved
from validated WebApp `initData`. Events are buffered in small batches and
written to `WebAppAnalyticsEvent`; indexes support latest-activity, per-user,
and per-session lookups.

The client does not submit input contents, search phrases, Telegram init data as
stored telemetry, page text, or full query strings. Click targets use stable
element identifiers/classes. Screen URLs omit query parameters. The Django
admin has a read-only event list for staff inspection.

The daily `cleanup_old_data_task` removes events older than 90 days. The strict
health report tracks Telegram bot log activity and WebApp activity separately;
the fast system snapshot exposes the last WebApp event as `last_actions.webapp`.

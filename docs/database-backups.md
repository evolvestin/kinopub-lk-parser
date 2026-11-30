# PostgreSQL backup schedule and load control

## Schedule

Celery Beat creates backups at **08:30 and 22:00 UTC**. The application and
Celery use UTC. `BackupManager` still checks whether the database changed since
the previous successful backup, so a scheduled run can skip an unchanged
database.

Before this change, Beat checked for a backup every hour. The latest ten
production backup records were also about an hour apart and ranged from 882 to
884 MB each. Moving to two checks per day reduces the scheduled checks from 24
to 2 per day, while retaining two recovery points on days with database
changes.

## Load control

`pg_dump` reads a consistent database snapshot and writes a compressed custom
archive. A full dump can compete with normal database work for reads and I/O.
The revised path addresses that in three ways:

- The dump stream is capped at **8 MiB/s** by default. A slower reader
  back-pressures `pg_dump` and its PostgreSQL connection, smoothing the read
  load instead of producing the archive as quickly as possible. Override the
  cap with `TELEGRAM_BACKUP_DUMP_MAX_MBPS`.
- The `pg_dump` client runs with `nice` level 10 and idle I/O priority, so its
  CPU and local file work yield to interactive workloads.
- A nine-hour Redis lock prevents overlapping backup runs while leaving room
  for a deliberately slower dump. The two scheduled times are 10.5 and 13.5
  hours apart.

The last recorded archive was 884,368,655 bytes. At the configured cap, writing
an archive that size takes at least about **105 seconds**, before upload and
other processing. Actual duration depends on data changes, compression, and
storage/network speed.

## Measurement status

The new code logs dump bytes and elapsed time separately from Telegram upload
time. The schedule, configured 8 MiB/s cap, `nice`/`ionice` command, and healthy
Celery/Beat services have been verified in production. A post-change backup has
not yet been run, so there is no measured before/after resource comparison.
The first run must use the normal backup command because it creates and sends a
full database dump to the configured private Telegram channel.

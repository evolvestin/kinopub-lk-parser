# PostgreSQL backup schedule and load control

## Schedule

The public `/backup` endpoint signals the existing Celery backup task.
It returns HTTP 200 with `{"duration_seconds": null}` until a backup completes
in the current cooldown window, then returns its duration in seconds. A Redis
hash reserves the window atomically for 86,100 seconds. Queue delivery is best
effort and a failed enqueue still consumes the window. The handler never queries
PostgreSQL. The task updates only its own live reservation without extending
the TTL. Celery Beat no longer schedules backups.

`BackupManager` checks whether the database changed since the previous
successful backup, so a signal can result in a skipped backup. The endpoint is
public and an arbitrary visitor can consume the window.

Before this change, Beat checked for a backup every hour. Recent production
records showed backups were being created throughout the day. Moving to two
checks per day reduces scheduled checks from 24 to 2 per day, while retaining
two recovery points on days with database changes.

## Load control

`pg_dump` reads a consistent database snapshot and writes a compressed custom
archive. The backup uploads database chunks first, followed by a separate tar archive of
`PUBLIC_ARTICLE_MEDIA_ROOT`. The manifest labels each artifact and lists its
parts, size, and SHA-256 digest, so large image archives do not get mixed into
the database dump. Restore verifies and restores each artifact separately. A
full dump can compete with normal database work for reads and I/O. The revised
path addresses this in three ways:

- The dump stream is capped at **8 MiB/s** by default. A slower reader
  back-pressures `pg_dump` and its PostgreSQL connection, smoothing the read
  load instead of producing the archive as quickly as possible. Override the
  cap with `TELEGRAM_BACKUP_DUMP_MAX_MBPS`.
- The `pg_dump` client runs with `nice` level 10 and idle I/O priority, so its
  CPU and local file work yield to interactive workloads.
- A nine-hour Redis lock prevents overlapping backup runs while leaving room
  for a deliberately slower dump.

The configured cap intentionally trades a longer dump for a smoother read and
write rate. Actual duration depends on data changes, compression, and
storage/network speed.

## Measurement status

The new code logs dump and upload elapsed times separately. The schedule,
configured 8 MiB/s cap, `nice`/`ionice` command, and healthy Celery/Beat
services have been verified in production.

On 2026-11-30, one explicitly requested production backup completed
successfully. The dump phase took **791.5 seconds**, the Telegram upload took
**73.1 seconds**, and the full command took **907.42 seconds** (15 minutes 7
seconds). This is the first measurement with the throttled dump path.

Sampled container resource readings during the run varied. PostgreSQL showed
0–85% CPU and 359–394 MiB RAM; the Celery container showed 56–169% CPU and
396–425 MiB RAM; Telegram Bot API showed 1% CPU and 12 MiB RAM. These are
occasional Docker stats snapshots, not time-weighted averages or isolated
measurements of the backup process. The worker container also runs normal
Celery work. The measurements support the intended tradeoff: the backup takes
longer while keeping memory use modest, and `nice`/`ionice` lowers its
scheduling priority when other work competes for CPU and storage.

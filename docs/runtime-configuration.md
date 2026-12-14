# Runtime configuration

Application settings that can vary by environment live in the `RuntimeSetting`
table. Each row is keyed by `(environment, key)`, where `environment` is `DEV`
or `PROD`. Django loads rows for the value of `ENVIRONMENT` at process startup;
the Telegram bot requests the public bot settings from the same environment.
Restart the affected service after changing a setting.

The `is_secret` field is a handling label only. Values, including secrets, are
stored as plain text in PostgreSQL and therefore are also present in database
backups. Do not print them, put them in logs, or include them in exports shared
outside the trusted deployment path. Only Django superusers can view or edit
these rows in the admin.

In addition, the local environment keeps a plaintext recovery snapshot on the
private Docker volume. This lets `restorebackup` put DEV settings back after a
PROD database backup replaces the local database.

After migrations, `sync_runtime_settings` restores the current environment's
private local snapshot when present, then inserts settings missing from the
database. It does not overwrite rows already stored in the database. Use the
`Настройки окружений` admin section to edit the `DEV` or `PROD` value. Boolean
switches such as `KINOPUB_HTTP_ENABLED` are stored separately for each
environment.

### Database-managed settings

Secrets (`is_secret=true`) include `GMAIL_EMAIL`, `GMAIL_PASSWORD`, KinoPub
credentials, API keys/tokens, the browser gateway token, the optional TMDB
proxy, the Django superuser password, and Django's `SECRET_KEY`. They remain
plain text in the database by design.

Non-secret settings include channel IDs and public URLs, the bot's display
name, `KINOPUB_HTTP_ENABLED` and browser-fallback switches, backup options,
timeouts, and other application behavior that may vary between DEV and PROD.
The allowlist and value types are defined in `app/runtime_config.py`; values
outside that list are not loaded from the table.

## Values that stay outside the table

These values are needed before the application can read PostgreSQL or start
Compose services:

- `ENVIRONMENT` selects the database rows and stays in `.env`.
- `BACKUP_BOT_TOKEN` is used only by `restorebackup` to read PROD backup files.
  Local development uses the PROD bot token here so the PROD bot can fetch its
  backup manifest. It is required when the local database is empty.
- `POSTGRES_PASSWORD` is a bootstrap secret; the application cannot read it
  from the database before connecting. `POSTGRES_DB` and `POSTGRES_USER` use
  shared defaults in Compose and Django settings and can be overridden by a
  deployment if needed.
- Host ports, bind addresses, Docker volume names, Compose profiles, and
  externally consumed tunnel settings belong to deployment configuration.
- Local-only frontend development host settings belong to the local Compose
  profile. Locally, `COMPOSE_PROFILES` is derived from `ENVIRONMENT`, and the
  frontend profile uses that same name. PROD-only tunnel credentials and ports
  belong to the deployment host and are not used by the application.

Compose reads ports and volume names before any application database is
available. Changing a database row cannot change those values on the next
build; update the deployment configuration and recreate the affected Compose
services instead. In particular, keep each environment's existing PostgreSQL
volume name.

## Bootstrap credentials loaded from the database

`BOT_TOKEN`, `TELEGRAM_API_ID`, and `TELEGRAM_API_HASH` are secret runtime
settings. After migrations and seeding, `sync_runtime_settings` writes the
required values to files on the private `runtime_config` Docker volume. The
bot and Telegram Bot API containers read their respective files at
startup. Editing these rows through Django admin refreshes the files; restart
the affected service to apply changes. The files contain plaintext secrets
and must not be copied into logs or committed.

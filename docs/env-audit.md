# Environment file audit

Reviewed the local and PROD `.env` variable names and compared configured
values without copying or publishing secret values. The local `.env` has since
been reduced to the bootstrap and deployment inputs listed below. The PROD
`.env` was later cleaned of obsolete Chisel settings; `WEB_BIND_IP` remains as
a Compose bind-address setting.

## Comparison findings

- The database name/user/password, Gmail credentials, main and auxiliary
  KinoPub credentials, browser gateway token, KinoPub code API token, Telegram
  API ID/hash, TMDB and Poiskkino keys, public article API token, and Django
  superuser password matched between the two files at review time.
- `BOT_TOKEN` differed, as required: each environment uses its own bot token.
  Local backup restore uses the separate `BACKUP_BOT_TOKEN` to fetch PROD
  backup files.
- Environment mode, channel IDs, site URLs, host ports, PostgreSQL volume
  names, and allowed email sender differed between environments.
- The initial PROD-only deployment values included Chisel auth/ports and the
  web bind IP. The Chisel service was removed from Compose, so its three stale
  variables were removed from PROD `.env`; `WEB_BIND_IP` remains in use.
  Local-only values included Compose profiles, a local DB backup filename, and
  the Vite development host.
- Neither `.env` defined `DJANGO_SECRET_KEY`; both processes previously fell
  back to Django's known insecure development key. The runtime settings seed
  now creates a random key in the database when no safe value exists.

These findings compare values at the time of review. Keep future changes
environment-specific in the `RuntimeSetting` table unless they are needed
before PostgreSQL or Compose is available.

## Local `.env` after minimization

The remaining local file contains `ENVIRONMENT`, the PROD-only backup
retrieval token, the PostgreSQL password, and local Compose ports/volume
settings. `POSTGRES_DB` and `POSTGRES_USER` use shared defaults in Compose and
Django settings. `COMPOSE_PROFILES` is derived from `ENVIRONMENT` so
there is one environment selector. Secret values are intentionally omitted
from this document.

## Configuration ownership

- **Database, one row per key:** runtime application credentials and toggles,
  channel IDs, site URLs, backup behavior, timeouts, and UI options. Each row
  has a Production value and an optional Local override. The
  `is_secret` marker identifies sensitive values; storage is plain text.
- **Application constants:** stable internal endpoints, fixed paths within
  containers, and values shared by environments. Do not put environment
  overrides here.
- **Deployment/bootstrap:** `ENVIRONMENT`, `BACKUP_BOT_TOKEN`, the PostgreSQL
  password, host ports/bind IP, Docker volume names, and Compose profiles.
  Compose and PostgreSQL need
  these before Django can read the settings table. `BOT_TOKEN` and Telegram
  API application credentials are loaded from the database into a private
  Docker volume for the services that need them.

The database-backed runtime configuration is deployed after the settings rows
were seeded and verified. Keep deployment/bootstrap values in each host's
`.env`; keep application credentials, channel IDs, URLs, and feature switches
in `RuntimeSetting` values. Before changing a host `.env`,
confirm the corresponding database values are present and that the deployed
revision loads them during startup.

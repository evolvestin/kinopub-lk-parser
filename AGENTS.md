# Agent operational notes

## Public articles

For publishing and updating public site articles, follow `docs/public-articles-api.md`. Use the configured dedicated token without printing or committing it. Verify the content against the actual product behavior before publication.

## Testing environment

Run project checks, migrations, and tests inside the Docker Compose services.
Do not use the host `.venv` for project verification; it may not match the
container runtime and dependencies.

## Browser usage

Use the ChatGPT in-app browser (`iab`) for local previews and browser-based
verification. Do not inspect, navigate, or automate external browser profiles
such as Chrome, Edge, or Opera unless the user explicitly asks for that in the
current request. If authentication is required, leave the in-app browser ready
for the user to sign in; do not automate credential entry.

## Health report metric isolation

Health reports are active diagnostics: every metric check must execute a
fresh, independent database query. Do not replace a health-report query with
a global snapshot, Redis cache, or another previously calculated result.
Optimize the SQL itself while preserving this isolation and freshness.

## PROD access and execution policy

The default environment for development, diagnostics, migrations, and tests is
the local Docker Compose stack. Do not connect to PROD merely because SSH
access is available or because PROD was mentioned earlier in the conversation.

PROD connection details:

```text
SSH: ssh root@157.173.101.93
Project: /root/kinopub-lk-parser
```

Connect to PROD or run any PROD command only after a separate, explicit user
request for that specific action and scope. This includes inspection that can
change state, deployments, migrations, service/container restarts or stops,
process termination, queue/task operations, and database changes. A general
request to investigate, test, or fix the project means use local Docker only
unless PROD access is explicitly requested in that request.

Never store or print SSH private keys, passwords, API tokens, 2FA codes, or
other credentials in this file, command output, commits, or logs.

## Required git-to-PROD deployment flow

When Codex runs in a sandbox where `.git` metadata is read-only, Git metadata
operations must be run through an explicitly approved elevated command using
the existing local Git identity and signing configuration. Do not create an
alternate clone, bypass signing, or commit as the agent. Source edits may stay
in the normal workspace; only the Git command that needs metadata write access
should be elevated.

Every release commit must have a valid GPG signature from the configured,
non-expiring signing key. Verify the created commit with `git verify-commit
HEAD` before pushing. Never use `--no-gpg-sign` or override
`commit.gpgsign=false` to get a release through. If the configured key is
missing, expired, or unusable, stop the release. Create or replace it with a
non-expiring signing-only key only when the user explicitly requests that key
change, then update the local Git signing-key configuration and verify a test
signature before continuing.

Never deploy source files by copying them directly to PROD. Do not use `scp`,
`rsync`, `sftp`, `docker cp`, or equivalent commands to place a working-tree
file into `/root/kinopub-lk-parser` or a PROD container. A deployment from
uncommitted local files is prohibited, even when the user explicitly asks to
update PROD.

For a requested PROD deployment, follow this order:

1. Make and review the change in the local repository.
2. Run the relevant checks inside the local Docker Compose services.
3. Confirm the intended files with `git status` and `git diff --check`.
4. Commit the complete change to Git with a descriptive message. If the
   commit cannot be created, stop and report the error; do not bypass Git by
   copying files.
5. Push the commit through the repository's normal remote/release flow. If a
   pull request or CI deployment is the repository's configured release path,
   use that path and wait for its result.
6. On PROD, deploy only the exact committed revision (or the revision selected
   by the approved release mechanism). Verify the revision before restarting
   services; never overwrite PROD's working tree with local files.
7. Recreate the affected services, verify `docker compose ps`, and report the
   deployed commit and health result.

If the normal remote, CI, or release mechanism is unavailable, stop before
changing PROD and report the blocker. Do not improvise a direct file copy.

## Safety rule for local PROD database clones

This repository is often run locally against a restored copy of the PROD
database; that local environment is allowed and is not inherently dangerous.
However, do not start or trigger Celery Beat queue processing, dispatch parser
tasks, or run any parser/queue task (including history parser, full scan, daily
sync, new episodes, gap scanner, `process_queues_task`, metadata/rating sync,
or any task that can contact KinoPub or send Telegram/2FA traffic) without the
user's explicit authorization for that exact run in a separate request.
Starting or inspecting the local stack, and reading container logs, database
records, or Redis state, is allowed without that authorization.

## KinoPub session end-to-end smoke test

The project has a safe, repeatable check for the HTTP history session:

1. The first process uses the production code endpoint to obtain the fresh
   2FA code, authenticates against the configured KinoPub site, opens the
   history page, and persists the session in a dedicated local vault.
2. A second independent process reuses that vault, opens the history page,
   and must not request another 2FA code.

The production code endpoint is:

```text
https://kinopub.webredirect.org/api/internal/kinopub-code/
```

The endpoint accepts an optional `after=<ISO-8601 timestamp>` query parameter;
use it to exclude codes that existed before the current login challenge.

The token is read from `KINOPUB_CODE_API_TOKEN`; never print it or the code.
The smoke test keeps its cookie file in `/data/kinopub-http-e2e` and must not
delete the normal `/data/kinopub-http-sessions` vault.

Run from the repository root after the local stack is up:

```bash
docker compose exec -T web python scripts/e2e_kinopub_session_smoke.py first --session-dir /data/kinopub-http-e2e
docker compose restart web
docker compose exec -T web python scripts/e2e_kinopub_session_smoke.py second --session-dir /data/kinopub-http-e2e
```

The first phase is allowed to request one real 2FA code. Polling starts only
after the local HTTP driver reaches the 2FA form, accepts a PROD code whose
source timestamp is within the login window, and imports at most one code.
This matters because the endpoint is global and the production scheduler may
issue a code for a different login. The second phase is not allowed to log in
and fails fast if the persisted session is missing or invalid. Use this only
when the user explicitly authorizes a real PROD credential/code check.

The PROD endpoint is backed by the PROD email-listener/database. A local
DEBUG stack with its email listener disabled does not populate that endpoint;
the first phase must therefore run while PROD is actively receiving the mail,
or after a fresh code is visible through the endpoint. A `404` response means
there is no eligible fresh PROD code and is not an HTTP login failure.

After deploying changes to PROD, recreate the web and worker services rather
than relying on an unchanged container, then verify `docker compose ps` before
running the smoke test. The web healthcheck intentionally uses `/robots.txt`,
not `/admin/login/`, so admin rendering cannot block dependent services.

For an HTTP history session, an empty KinoPub document is a recoverable stale
session signal: reload the same URL once, wait for the full response, and let
the resulting `/user/login` redirect enter the normal re-authentication path.
Do not classify that empty response as an invalid OTP or request a resend.

HTTP authentication is serialized with a Redis lock across Celery processes.
If HTTP 2FA times out, do not start the browser fallback: that would create a
second login challenge and spam the Telegram channel. Inspect whether the
email-listener stored a fresh `Code` and whether the PROD endpoint has a fresh
value before retrying.

When `SITE_URL` is an HTTP alias such as `http://8i1n.pkr.ovh`, the HTTP
driver may receive the login form over HTTP while the 2FA submission must be
sent to the HTTPS form endpoint. Keep the HTTPS upgrade for the second POST;
otherwise KinoPub can answer `400 Bad Request` even for a fresh valid code.

## Person duplicate policy

Kinopoisk-only person duplicates are real duplicates, but the metric remains
useful as a backlog/health check for unresolved old records and any new records
that have not yet been matched:

* Continue to display and calculate the Kinopoisk duplicate metric, including
  duplicate `kp_photo_url` groups.
* Store the source `persons[].id` from the existing Poiskkino movie response as
  `Person.kinopoisk_person_id`. Do not make this field unique: source IDs are
  preserved on local alias rows when the same KP photo already has a canonical
  row. Do not delete existing rows automatically.
* Future person matching must first compare `kinopoisk_person_id`; when the ID
  is new, an exact usable `kp_photo_url` is the authoritative identity fallback
  and the new source ID must be linked as an alias instead of creating another
  root row. Only when both source ID and KP photo are unavailable may the
  existing name fallback be used. The ID is stored from the current movie
  request and must not cause an extra request to `/person/{id}` or otherwise
  increase Kinopoisk API traffic.
* Do not use IMDb identity, IMDb fields, or IMDb duplicate findings as evidence
  for person matching, and do not modify IMDb duplicates at all. IMDb is
  explicitly out of scope for person deduplication.

## Series crew display policy

Follow `docs/series-participation.md` when changing show crew or episode counts.
The show card uses existing `ShowCrew` entries and role grouping. Never expand
the card with roles or people found only in `SeriesParticipation`. Show known
counts as compact badges on existing people, and omit unknown counts. Keep
participation rankings independent of the card. Cover these boundaries in
regression checks when changing the API or UI.

## External rating storage policy

* `ExternalRating.kp` is the authoritative Kinopoisk rating field. New code,
  metrics, reports, admin filters, and API reads must use `ext_rating__kp` or
  the related `ExternalRating.kp` value.
* `Show.kinopoisk_rating` is a deprecated legacy mirror retained only for
  compatibility with old parser/full-scan/UI paths. Do not use it for new
  logic or restore it from another source. Remove the field after all legacy
  readers and writers have been migrated to `ExternalRating.kp`.
* `Show.poiskkino_updated_at` is the Kinopoisk/Poiskkino freshness marker.
  `Show.imdb_rating_updated_at` is the IMDb freshness marker. Do not use the
  shared `ExternalRating.updated_at` as a source-specific freshness metric.

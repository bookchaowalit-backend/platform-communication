# Communication runtime pilot

Status: hosted on Railway. API `communication-api` (CLI deploy) and cron worker
`communication-worker` (every 30 minutes, since 2026-11-10); email via Resend smoke-tested to
`delivered` on 2026-11-10. Correlation: `SHARED-INFRA-2026-10-15`. Contract activation
is not claimed yet. The legacy contract's scaffolded migration marker stays
unchanged because its guard requires activation evidence.

## Installation and lifecycle

Python >=3.12, PostgreSQL >=16. Nothing is published to PyPI. Local editing
uses `pip install -e . --no-deps` after installing the reviewed core and runtime
dependencies. Both Railway services deploy the same upload (`git archive` of main, no file
swap); `.railway/railway.ts` declares their settings: the API (healthcheck `/readyz`) and the
cron worker (start command, `*/30 * * * *`, restart NEVER).

### Container image

`docker build .` works from a clean checkout; no pre-staged `wheelhouse/` is
needed. The `Dockerfile` is two stages:

1. `build` (`python:3.12-slim` plus `git`): `pip wheel` builds this service's wheel
   and `platform-backend-core` from the same reviewed commit CI installs
   (`21d5f44d26220080cbed43b9807979dc84a8533a`), with all transitive dependencies.
2. `runtime` (`python:3.12-slim`, no git, no build tools): installs only those
   wheels with `--no-index`, runs as UID/GID `65532`, `PORT=8080`, and keeps
   `CMD ["python", "-m", "platform_communication", "serve"]`. Run `migrate` as a
   separate one-off with the DDL-role `DATABASE_URL`, and `worker` as its own
   service, both from the same image with a command override.

`.dockerignore` keeps `.git`, `.venv`, build output and `.env*` out of the build
context. CI job `image` in `shared-runtime.yml` runs `docker build` on every push
and pull request, then checks that the image imports the service and runs as a
non-root user. It never pushes or deploys. `tests/test_build_hygiene.py`
(part of `scripts/check.sh`) fails if the Dockerfile copies a git-ignored path,
stops being multi-stage, pins a core commit other than the workflow's, runs the
final stage as root or changes the CMD, if CI stops building the image, or if any
workflow `uses:` is not pinned to a 40-hex commit SHA (tags go in a trailing
comment). Upgrading the core means changing the commit in the workflow, the
Dockerfile and `[tool.uv.sources]` together; the tests fail on any mismatch.

- `python -m platform_communication migrate`: explicit migration with DDL-role `DATABASE_URL`.
- `python -m platform_communication serve`: separate nonowner, NOSUPERUSER NOBYPASSRLS
  runtime `DATABASE_URL`; `PORT` defaults to 8080. Maximum API concurrency 100,
  pool 8, SQL timeout 10 seconds, HTTP boundary 30 seconds.
- Configure `JWT_ISSUER`, `JWT_AUDIENCE`, and exactly one `JWT_PUBLIC_KEY`
  (public PEM) or `JWT_JWKS_URL` (trusted HTTPS). Credentials never come from
  files or token-supplied URLs. Use the shared-core workspace RS256 profile.
- Optional `SENTRY_DSN` turns on error reporting (unset = off); see
  `src/platform_communication/_sentry.py` for what is scrubbed (no bodies, headers, URLs,
  recipients, emails or phone numbers). `SENTRY_ENVIRONMENT` defaults to `production`.
- `GET /healthz` and `/readyz` are public probes; `GET /metrics` needs the `metrics:read`
  scope (2026-11-10). No generated `/docs`, `/redoc` or `/openapi.json` is served.
  Readiness checks exact applied migration versions/checksums, table RLS, effective
  schema USAGE/history SELECT and every required table operation individually;
  missing schema returns generic 503. Setup and serving are separate commands.
- Python interface `platform_communication.app:create_app(database, verifier)` and
  `platform_communication.migrations.MIGRATIONS` support explicit dependency injection.

The DDL role owns the schema. Grant runtime schema USAGE, SELECT on
`platform_schema_migrations`, and only needed table permissions below. Do not
grant ownership, CREATE, TRUNCATE, schema-history writes or migration execution.
Use a dedicated database per service; no other service's tables are imported.
Runtime role and backup/restore provisioning remain operator release work.
All workspace authority comes from JWT `ws`, actor from JWT `sub`; body/header
workspace fields never select tenant context. API validation errors are generic.

## Verification and release gate

Run original `bash scripts/check.sh`, then `PLATFORM_TEST_DSN=<explicit disposable
local admin DSN> python -m pytest -q`. Without that DSN the PostgreSQL cases
visibly skip and provide no durability evidence. Runtime tests use unique
throwaway databases and NOSUPERUSER NOBYPASSRLS roles, real JWT signatures,
concurrent independent connections, and HTTP requests. Tests never call live
providers. Local verification uses Python 3.14/PostgreSQL 18; the 3.12/16 floor
is specified but was not executed. One upstream Starlette/httpx deprecation
warning remains. Production load, backup restore, credential rotation, ingress
policy and full provider acceptance belong to integration/release gates.

Rollback stops this optional runtime and restores consumers to the previous
adapter. Do not downgrade applied SQL or overwrite a live database. Restore
only to a new isolated database and verify synthetic workspace reads before
cutover. Coordinate backup encryption with the owning operator; no scheduled deletion or
backup credential access is implemented here (retention clears content, see below).

### Rolling out delivery-alert migration 0004

The API compatibility release accepts the complete history through `0003` and the same history
with the reviewed checksum for `0004`. The explicit migration command in this release still
applies through `0003`. The delivery-alert release applies and requires `0004`.

1. Release the compatibility API while the database is on `0003`. Verify `/readyz` and an authorized
   enqueue and replay using the runtime role in the release environment.
2. Pause dispatch for the old delivery worker and let any active run finish. Use the migration
   command from the delivery-alert release with the migration role. Run the change in a window
   that can absorb table locking while PostgreSQL applies the DDL and builds the index.
3. Confirm the compatibility API is ready on `0004`. Release the delivery-alert API and worker,
   confirm readiness and delivery monitoring, then resume dispatch. The new worker records
   permanent delivery failures for the monitor as it processes rows.
4. If the new API needs rollback, restore the compatibility API with `0004` still applied.
   Keep the delivery-alert worker running if healthy. If the worker also needs rollback,
   pause dispatch and reconcile the outbox before resuming with the previous worker.

## Outbox API and workers

Grant runtime SELECT, INSERT, UPDATE on `message_outbox`; SELECT on migration
history. `POST /v1/messages` (`messages:write`, required `Idempotency-Key`)
accepts channel `email|sms|push|telegram`, bounded channel-valid recipient,
body 1..4096 characters, template `plain|html` (HTML only for email), and
`max_attempts` 1..10 (default 5). Response 202 means durably queued.
Changed canonical payload for a key returns 409. Queue capacity is 10,000
queued/leased/sending/uncertain rows per workspace, serialized transactionally;
full capacity returns 429, while exact replays still succeed. No caller URL
selects a provider. HTML content is escaped, plain text is sent without
provider markup parsing. Email uses a fixed Notification subject.

`GET /v1/messages` / `GET /v1/messages/{uuid}` require `messages:read`.
Page limit 1..100, optional after UUID, ordered by UUID; concurrent appends
are not snapshot pagination. Responses include only the scoped message,
status/attempts/times, never provider credentials or internal lease tokens.

`python -m platform_communication worker` requires explicit operator-injected
`COMMUNICATION_WORKSPACE_ID` and runtime `DATABASE_URL`. It processes only that
workspace; one worker process is sequential, independently replicable and
handles SIGTERM. Library `DeliveryWorker(OutboxStore(database), adapters)` /
`run_one(workspace)` supports an external trusted scheduler. No global
cross-tenant table reader or caller-selected worker workspace is exposed.
Bound the process/replica count to the database pool budget. Default lease is
30 seconds. Claim uses SKIP LOCKED; persisted sending precedes provider I/O;
finish requires matching unexpired lease token. Expired presend leases recover;
expired sending becomes `uncertain`, because the send may already have happened.

`worker --until-empty` drains every due message (at most 500 per run), then exits 0.
Production runs it as the Railway cron service `communication-worker` every 30 minutes
(`.railway/railway.ts`). A due message normally waits up to one cron interval; backlog, retries,
and scheduler delay can extend delivery time. Neon can scale to zero between runs.
The default mode (no flag) keeps polling every 0.5 seconds;
do not run it on the free Neon plan: it keeps compute awake (~182 CU-h/month vs 100).
With `HEARTBEAT_URL` (https) and `HEARTBEAT_TOKEN` set, each `--until-empty` run posts
`{"ok", "cron_ok", "failed", "handled", "delivery"}`. The top-level `ok` drives the monitor.
The `cron_ok` field describes whether the run finished. If delivery needs attention, the heartbeat
reports `ok: false` with `delivery_uncertain` or `delivery_dead` in `failed`. An execution failure
posts `cron_ok: false` and `failed: ["communication-worker"]`. The uptime monitor also alerts
when the job is silent for two hours.

The heartbeat carries counts and fixed labels. It counts unresolved `uncertain` rows on every
run and reports up to 500 new `dead` rows from the worker's workspace. Permanent failures remain
pending until the monitor replies with `{"recorded":true}` and the worker saves its acknowledgement. A
retry of the same failure labels belongs to the same alert streak at the monitor. The
`messages:read` scoped API opens the affected workspace's rows for investigation.

Follow the [staged rollout for migration `0004`](#rolling-out-delivery-alert-migration-0004)
before running the updated worker and API. The migration preserves historical `dead` rows as audit history. New
permanent failures are recorded for alerting, and existing `uncertain` rows appear on the next
heartbeat.

Delivery attempts are bounded with exponential delay capped at 3600 seconds.
A known 429 rejection retries; 4xx permanent rejection becomes dead; redirects,
5xx, malformed success, response >64 KiB, timeout or worker crash after marking
sending become uncertain. Unknown exceptions are redacted and uncertain.
Uncertain rows never automatically resend; reconcile with provider logs before
an operator-controlled new send. There is no exactly-once external guarantee,
no automatic replay of ambiguous sends, and no manual retry API that could
silently duplicate effects. A successful provider response means accepted by
provider, not delivered to a recipient. Delivery callbacks are not implemented.

`app:create_app(..., adapters={...})` supports injected test/provider adapters.
API readiness needs at least one configured adapter plus current schema/RLS;
posting to a disabled channel returns 503. Built-in adapters read only these
explicit injected variables; absent/incomplete config disables the channel:

| Channel | Variables | Fixed provider API |
|---|---|---|
| email | RESEND_API_KEY, RESEND_FROM | api.resend.com/emails |
| sms | TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM | api.twilio.com |
| push | FCM_PROJECT_ID, FCM_ACCESS_TOKEN | fcm.googleapis.com |
| telegram | TELEGRAM_BOT_TOKEN | api.telegram.org |

FCM token is already scoped and externally refreshed; the adapter never
looks up service-account files or mints tokens. Stable Resend Idempotency-Key
is `message/<UUID>` on every attempt; other adapters have no assumed provider
dedupe. No retries follow ambiguous provider acceptance even for Resend.
Provider HTTP uses fixed HTTPS endpoints, no redirects or environment proxies,
5-second I/O timeout plus elapsed-response deadline checked per chunk, bounded
response, no payload/credential exception text. A single outstanding socket
operation can finish after the elapsed deadline, within its own I/O timeout.

Protocol references checked 2026-10-15:
[Resend](https://resend.com/docs/api-reference/emails/send-email),
[Twilio](https://www.twilio.com/docs/messaging/api/message-resource),
[FCM](https://firebase.google.com/docs/cloud-messaging/send/v1-api),
[Telegram](https://core.telegram.org/bots/api#sendmessage).
No real external messages, delivery credentials or customer data were used.
Retention (2026-11-10): each `worker --until-empty` run clears `body` and `subject` of
`delivered`, `dead` and `suppressed` messages older than `COMMUNICATION_RETENTION_DAYS`
(default 30, 7..3650; a bad value fails the run). It is an UPDATE: the runtime role has
no DELETE. Ids, status, recipient and its hash stay, so replays, reconciliation and
unsubscribe links in old emails still work. `queued`, `sending` and `uncertain` rows
keep their content. No rows are deleted; that would need an owner-granted DELETE.

## Local verification record — 2026-10-15

- Initial runtime suite was RED during collection because the new service
  package/store did not exist. This is missing-interface evidence, not an
  assertion-level behavioral failure.
- An assertion-level regression test removed applied migration history and
  observed the developer readiness endpoint incorrectly return 200; after
  adding exact checksum/version checks it returns 503. The same history
  checks are present in all three services.
- Final full suite: `57 passed`, no database skips, one upstream warning.
- Original `bash scripts/check.sh`: passed, 38 legacy unit tests.
- Isolated wheel build and import: passed. No wheel publication, container
  build, live provider operation, push or deployment was performed.
- Additional assertion-level RED/GREEN evidence: disabled Resend send raised
  TypeError before its generic disabled guard; elapsed-response deadline test
  accepted a response after the deadline before the elapsed check. Both now
  raise the generic DeliveryError. A new queue-capacity test first failed on
  missing QueueFull, then passed after durable serialized capacity admission.
- Real PostgreSQL cases cover concurrent create dedupe, distinct concurrent
  claims, presend lease recovery, stale/expired completion denial, ambiguous
  sending quarantine, bounded retry/dead-letter, persisted-before-send state,
  cross-workspace reads and RLS WITH CHECK writes. Provider wire tests use
  only injected HTTP transports and synthetic fixtures.

## Independent review correction — 2026-10-15

Round 1 reproduced 2 assertion-level failures before fixes in this service.
Readiness now checks effective `public` schema USAGE, history SELECT, and
separate SELECT/INSERT/UPDATE privileges for writable tables, plus DELETE for
feature flags. It does not interpret comma-separated privilege lists as an
all-required check (PostgreSQL treats those as any privilege). Each required
privilege is revoked independently in a disposable runtime role: ready changes
200 to 503, then returns to 200 after restoration. All audit forbidden
UPDATE/DELETE/TRUNCATE checks remain; each is also granted independently in
regression tests and correctly makes security not ready.

Full PostgreSQL-backed suite after correction: `62 passed`, no database
skips, one unchanged upstream Starlette/httpx warning. Original offline check
also passed. Migration 0001 SQL/checksum is unchanged.

## Pooled connection reuse

Store queries that return mappings use cursor-scoped `dict_row`; they do not
change the pooled connection row factory. Single-connection PostgreSQL
regressions cover successful traffic, conflicts, rollback and foreign-workspace
reads followed by repeated service and shared-core readiness checks.

## Opt-out, email subject and retry default — 2026-10-28

Implements the BOO-150 rules the owner accepted on 2026-10-16 in this runtime
(migration `0002`); the runtime is still not activated.

- `POST /v1/opt-outs` (`opt-outs:write`) takes `channel` (`email|sms|push|telegram`
  or `*` for every channel), `recipient`, `source` (`owner.global`,
  `email.list_unsubscribe`, `provider.blocked`) and an external `event_id`.
  201 `created`, 200 `existing`: a replayed event id or an address that is already
  blocked changes nothing; an event id reused for another channel or address is
  409. Validation errors are generic 422 (domain `InvalidInput` only; see 2026-10-29).
- `message_opt_out` stores only `sha256("recipient:" + address)` (emails lowercased),
  never the address. Forced RLS per workspace; readiness requires it and runtime
  SELECT/INSERT on the table.
- Enforcement happens before any provider call and counts no attempt: `create`
  marks a message to a blocked address `suppressed`, `claim` suppresses queued rows
  (and expired presend leases, giving the attempt back), and `mark_sending`
  suppresses a row whose opt-out arrived after the claim. `suppressed` is terminal
  and does not count toward queue capacity.
- A Telegram 403 whose body says `bot was blocked by the user` is dead and records a
  `provider.blocked` opt-out (event id `provider:<message id>`), so later sends to
  that chat are suppressed. Other 403s are dead only.
- Email takes an optional `subject` (1..200 characters, not blank, no Unicode
  control, format or line/paragraph separator characters,
  email only, part of the idempotency fingerprint only when set, so keys written
  without one still replay); without it Resend still gets
  `Notification`.
- `max_attempts` defaults to 3, the accepted retry policy.

Not done here: routing LINE `unfollow` from `/api/webhook/line` and a
`recipient_ref` model.

Verification: 111 passed, 5 skipped (server-parity cases that need the pinned
upstream checkout), against PostgreSQL 16 via `pgserver`, Python 3.12. The new
tests in `runtime_tests/test_opt_out.py` failed first (11 of 11, then the two
readiness cases) and pass now. Ruff clean, including the 32 findings the branch
had against main's Ruff gate.

## Keyed hashes and one-click unsubscribe — 2026-10-29

- `COMMUNICATION_SECRET` (at least 32 characters, Infisical
  `/platform-communication`) is required by `serve` and `worker`; without it the
  store refuses to start. Two keys are derived from it: one for recipient hashes,
  one for unsubscribe tokens.
- Recipient hashes are HMAC-SHA256 of the normalized address (migration `0003`):
  every message stores its hash and SQL compares stored hashes, so the key never
  reaches the database. A dump no longer lets someone brute-force phone numbers or
  chat ids without the secret. Changing the secret orphans existing opt-outs, so
  rotate it only with a rehash plan.
- With `COMMUNICATION_PUBLIC_URL` set to a plain https origin, every email carries
  RFC 8058 `List-Unsubscribe` and `List-Unsubscribe-Post` headers. The link holds a
  signed token (workspace id, message id, 128-bit HMAC tag), never the address.
- `GET /v1/unsubscribe?t=` shows a confirmation page with a POST button.
  `POST /v1/unsubscribe?t=` with body `List-Unsubscribe=One-Click` records an
  `email.list_unsubscribe` opt-out (event id `unsubscribe:<message id>`, so a repeat
  click is a no-op; the `unsubscribe:` and `provider:` event-id prefixes are reserved,
  so `POST /v1/opt-outs` cannot pre-claim them). Only the exact token string the
  service issues verifies. Bad or foreign tokens are a generic 404, other bodies 400. Pages
  never show the address and send `no-store`, `no-referrer` and a CSP that allows no
  scripts. These routes need no JWT: the signed token is the authority.

## Staging plan (superseded: production was deployed directly; kept for history)

Blocked until then: the Neon `empire-platform` free compute quota is exhausted
until 2026-11-01 and Railway deploys stop at an approval step. Each step below
needs the owner's go; nothing has been deployed.

1. Database: a dedicated database for this service (no shared tables), a DDL role
   for `migrate` and a separate NOSUPERUSER NOBYPASSRLS runtime role with the grants
   above (`message_outbox` SELECT/INSERT/UPDATE, `message_opt_out` SELECT/INSERT,
   history SELECT). Connection strings and a new random `COMMUNICATION_SECRET` go
   to Infisical `/platform-communication`.
2. Sender: verify a sending domain in Resend (owner, dashboard: the Infisical
   `/resend` key is send-only and cannot list domains) and set `RESEND_FROM`.
3. Image: `docker build .` (see "Container image"; CI already builds it on every
   push) and deploy one Railway service for
   `serve` and one for `worker` with `COMMUNICATION_WORKSPACE_ID`, JWT issuer
   `empire-platform`, `RESEND_API_KEY`, `RESEND_FROM`, `COMMUNICATION_SECRET` and
   `COMMUNICATION_PUBLIC_URL` (the service's public https origin). Run `migrate` once with the
   DDL role. Approve the pending deployment through GraphQL.
4. Smoke test: `/readyz` 200; one `POST /v1/messages` to an owner address with a
   service token (`messages:write`) reaches `delivered`; a replay returns the same
   id; the delivered mail shows an unsubscribe option, and clicking it suppresses the
   next message to that address with 0 attempts.
5. Then add Sentry and the uptime monitor, and only after that move a first
   consumer (the portfolio contact form) with a rollback to its current path.

## Build hygiene — 2026-10-29 (branch `build-hygiene`)

Ported from `platform-developer` `8047108`: the `Dockerfile` is now the
multi-stage clean-checkout build under "Container image", every workflow action
is pinned to a commit SHA (`11d5960a...` = `actions/checkout` v4,
`a26af69b...` = `actions/setup-python` v5, tag in a trailing comment), and the
new CI job `image` builds the image without pushing it. Error handling is
unchanged.

RED (test written first, run against the old files): `python3 -m unittest
tests.test_build_hygiene`: 5 of 7 failed (unpinned `actions/checkout@v4` / `actions/setup-python@v5` in both workflows; `wheelhouse` in the Dockerfile; one `FROM`; no core commit in the Dockerfile; no `docker build` step). The checker self-test and the existing non-root `USER` passed.

GREEN: `bash scripts/check.sh` 81 unit tests OK; `ruff check .` clean.
The database tests run in the CI `runtime` job against PostgreSQL 16; the image
build is verified only by the CI `image` job (no local Docker). Nothing was
pushed to a registry or deployed.

## 422 only for domain input — 2026-10-29 (branch `invalid-input`)

Ported from `platform-developer` `8047108` and `platform-commerce` `main`. The app
mapped every `ValueError` to 422 `Invalid message`, so a server bug surfaced as a
client error. Validation now raises `InvalidInput(ValueError)` (in
`platform_communication/errors.py`, re-exported by `store`), and only that maps
to 422. Request-schema errors keep the core's 422; any other exception, including
an unexpected `ValueError`, is the shared core's redacted 500.

`InvalidInput`: `create` (key, recipient, body, template, attempts, subject),
`list` limit, `record_opt_out` (channel, recipient, source, event id) and
`render_template` for an unknown template. Deliberately still a plain
`ValueError` (never 422): the `Keys` secret check and `OutboxStore` capacity
(startup fail-closed: `create_app` still raises without `COMMUNICATION_SECRET`),
the worker-only `claim` lease and `finish` outcome arguments, and the `worker`
command's "no delivery adapters" exit. `unsubscribe_link` still treats a missing
secret as "no link". Readiness is unchanged.

RED (`runtime_tests/test_error_mapping.py` written first): collection error,
`InvalidInput` missing. With a temporary `InvalidInput = ValueError` stand-in:
5 failed (`test_unexpected_value_error_is_redacted_500` `assert 422 == 500`, and
the four "stays a plain ValueError" cases), 15 passed.

GREEN: `PLATFORM_TEST_DSN=... pytest -q` 164 passed, 5 skipped (the
`PLATFORM_NOTIFICATIONS_API` checkout gate tests CI runs), 59 subtests, against
PostgreSQL 16 (`pgserver`); `bash scripts/check.sh` 81 tests OK; `ruff check .`
clean. Nothing deployed.

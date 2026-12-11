# Paper deployment: backup and recovery

Only one scheduler may run against a dedicated paper account. The SQLite
database contains research, account snapshots and order journals. Treat all
copies as confidential. Never commit them, upload them as CI artifacts, or
store them alongside public files. Back up the local operator configuration
separately using an encrypted secret store; the database backup is not an
export of credentials, environment variables or kill-switch files.

## Backup

From the application's Compose directory (use the host's normal Docker
authorization, including sudo where required):

```sh
umask 077
stamp=$(date -u +%Y%m%dT%H%M%SZ)
# Keep exports outside the source checkout and Docker build context.
export_dir=$(mktemp -d "$HOME/alfred-backup.XXXXXXXX")
docker compose exec -T alfred python -m alfred.backup /data/alfred.db "/data/backup-$stamp.db"
docker compose cp "alfred:/data/backup-$stamp.db" "$export_dir/backup-$stamp.db"
chmod 600 "$export_dir/backup-$stamp.db"
```

The SQLite online backup API captures a consistent committed snapshot,
including committed WAL contents. The command verifies database integrity and
publishes a standalone file without overwriting an existing destination. It
does not pause the scheduler, invoke providers, or change broker permissions.
The copy can be behind ongoing writes; record its creation time. Use only a
trusted, private destination directory on a local filesystem supporting hard
links and fsync. A busy backup may fail after its copy-phase deadline; retry
later, not by copying live database files with cp. An interrupted process may
leave a hidden temporary file; inspect and remove it only after confirming
no backup process is running.

Copy the export to encrypted, access-controlled storage outside the Docker
volume, verify the transferred file's checksum and test recovery periodically.
Before using a private, quiescent export for recovery, check it independently
(for example, while the temporary volume copy still exists):

```sh
docker compose exec -T alfred python -m alfred.recovery_check "/data/backup-$stamp.db"
```

For an off-host copy, run the same module against a read-only mount of a
trusted staging copy. The command checks SQLite integrity, required core
journal tables and columns, and declared foreign-key consistency. It rejects
sidecars, symlink targets and WAL-format headers; it uses immutable SQLite
mode and therefore must **never** be pointed at an active database or a file
that may change during the check. It creates no database files and prints
fixed JSON flags, not journal data or file paths. Exit 1 indicates failure.
This is not a full semantic schema audit, authenticity/checksum verification,
proof of backup freshness, or brokerage reconciliation. It does not authorize
execution. The offline CI smoke now restores an export to a distinct scratch
database, starts one disabled scheduler cycle, and verifies that the original
decision survives alongside the new decision. This does not test your host's
actual volume or backup transfer process.
After confirming the export is safely stored, remove the temporary volume
copy with a targeted command. Apply your retention policy to exports. Never
run docker compose down -v as part of routine maintenance.

## Recovery drill / incident recovery

**Do not restore an old database and resume execution.** Orders, fills and
cancellations after the backup may be missing from its journal; restoring an
old snapshot cannot undo broker-side actions. Stop the original scheduler and
disable execution. Inspect and manage outstanding orders through the paper
broker's independent operator interface. A kill-switch file blocks subsequent
automated mutations but does not cancel existing broker orders.

1. Preserve the original data volume and database, including sidecars, for
   investigation. Do not overwrite them or change the original account binding.
2. Make a private working copy of the backup in a new, empty volume using a
   separate Compose project name. The backup command can copy a standalone
   backup to a fresh database. Ensure the container UID 10001 can read the
   exported file (for example, grant that UID a read ACL on a dedicated staging
   copy; do not grant public access).
3. From the original Compose directory, after stopping the old service:

   ```sh
   docker compose stop alfred
   # Replace the example path and choose a new, unused project name.
   docker compose -p alfred-recovery run --rm --no-deps \
     -v /absolute/private/staging/backup.db:/recovery/backup.db:ro \
     --entrypoint python alfred -m alfred.backup /recovery/backup.db /data/alfred.db
   docker compose -p alfred-recovery run --rm --no-deps \
     -e TRADING_MODE=test -e AI_AGENT_ENABLED=false \
     -e PAPER_EXECUTION_ENABLED=false -e ALPACA_MONITOR_ENABLED=false alfred --once
   ```

   The one-off offline cycle verifies the recovered application can open the
   database; it may append a HOLD record. The fresh volume is separate from the
   production volume. Never run both schedulers with broker access.
4. Verify the expected historical cycles, evidence and journals, and verify
   account identity. Compare all broker orders, positions, fills and cash
   movements since the backup against the recovered history. Keep automated
   writes disabled: this release has no automated repair of a lost journal or
   safe broker-history backfill. Resolve discrepancies before any separate
   execution-readiness decision. An integrity check alone is not reconciliation.

Live mode is still rejected. This runbook is not live-mode authorization or
proof of recovery readiness on a particular host.

## Scheduler liveness

The Docker image checks scheduler progress every 30 seconds, with a 60-second
startup grace period and three consecutive failures required for an unhealthy
status. The scheduler publishes a private, atomic heartbeat on the ephemeral
`/tmp` filesystem (mounted as a restricted tmpfs by Compose). Idle waits
refresh every 30 seconds; an idle heartbeat older than 90 seconds or an active
cycle heartbeat older than 15 minutes fails the probe. These are fixed
operational thresholds, independent of the evaluation interval. A legitimately
long cycle can be reported unhealthy. The probe makes no network requests,
does not read portfolio contents and does not change execution permissions.

```sh
docker compose ps
docker compose exec -T alfred python -m alfred.health
docker compose logs --tail=100 alfred
```

A healthy heartbeat means the scheduler is alive or within its active-cycle
deadline, not that its latest analysis succeeded or that brokerage state is
reconciled. Check cycle results separately. Docker's restart policy restarts
exited containers, not merely unhealthy ones. Alert on unhealthy status using
the host's monitoring system; do not blindly restart a stalled execution cycle.
If paper execution was enabled, inspect outstanding orders and reconcile
ambiguous writes before resuming. The health check neither cancels orders nor
enforces a cycle deadline. The heartbeat is disabled for local Python runs
unless an operator supplies a private writable path in ALFRED_HEALTH_PATH.

## Local operational status

Inspect persisted evidence without invoking providers or starting a cycle:

```sh
docker compose exec -T alfred python -m alfred.operational_status
```

The JSON report reads a consistent read-only SQLite transaction. It reports
the most recent scheduled monitor decision's classified outcome, latest agent
cycle status and timestamps, count of unfinished agent cycles, last paper
snapshot timestamp, and counts of nonterminal owned order intents, unconfirmed
submissions and ambiguous cancellation attempts. Missing journal tables and
unobserved values are reported as null or not_observed, not as a successful
check. A missing or invalid database yields a sanitized error and nonzero exit.
No account IDs, symbols, order IDs, balances, summaries or credentials are
included. Read-only SQLite may still use its WAL shared-memory sidecar.

This is historical evidence, not a live readiness test. The monitor result
describes its last recorded attempt only, may predate current configuration,
and is not a comprehensive reconciliation of broker history. Research-only
cycles may capture newer snapshots independently. An unfinished cycle may
still be active; old interrupted reservations remain visible. Nonterminal
orders include normal open orders as well as uncertain submissions. A zero
count cannot establish that no external broker orders exist. An acknowledged
cancellation is not necessarily terminal. The command never authorizes
execution and exits successfully when the report is readable, even if it
contains operational problems. Combine it with scheduler health, cycle logs
and independent brokerage checks before deciding how to respond.

### Structured monitor outcomes

New scheduler monitor decisions persist a fixed outcome code and (only after
successful owned-intent reconciliation) the number of intents reconciled.
The outcome and corresponding decision commit together; a failed metadata
write rolls back the decision. The portfolio snapshot and order reconciliation
transactions still commit independently before the decision, so a crash may
leave newer evidence without a completed monitor outcome.

The report identifies the source as `structured` or `legacy_rationale`.
Existing decisions remain unchanged and are classified by the older exact
rationale mapping only if the latest scheduled decision lacks structured
metadata. No historical reconciliation counts are inferred. Zero reconciled
intents means no pending owned intents were refreshed by that invocation;
it does not establish that the brokerage account has no outstanding orders.
These outcomes describe monitor operations only, not all execution-gateway
reconciliation attempts, current brokerage state or permission to trade.

## Single scheduler ownership

The scheduler (including `--once`) acquires a nonblocking exclusive OS lock
on a private sibling file named `<database>.scheduler.lock` before opening
SQLite, writing its heartbeat or constructing provider clients. It holds the
lock throughout its lifetime. A second scheduler for the same canonical
database path exits nonzero; the kernel releases the lock when its owner exits
or is killed. Never delete or replace the lock file while any scheduler might
be running. A remaining lock file alone does not mean the lock is held.

Use a trusted local Linux filesystem supporting flock, with one dedicated
volume and one scheduler per paper account. This advisory lock is not a
distributed lock: separate database copies, hard-linked database aliases,
different volumes, older application versions and noncooperating processes
can bypass it. Do not use database hard links or change the database/lock
paths while running. Do not run two separate journals against the same
brokerage account. The independent paper mutation lock and risk checks
remain in place. Backups and read-only operational status can run concurrently;
a restored database must still be reconciled before enabling execution.

## Operational alert probe

Run this independently of the scheduler from the application Compose directory:

```sh
docker compose exec -T alfred python -m alfred.operational_alerts
```

The command emits only fixed JSON alert codes and exits 0 when no conditions
were detected, 1 when one or more alert conditions were detected, or 2 when
configuration or local journal evidence could not be read. The probe uses
the running container's configuration, local heartbeat and read-only
operational report; it makes no broker or model calls. It never grants
execution authorization or modifies the scheduler. The exit status is
independent of Docker health.

Alert conditions include unavailable/stale scheduler heartbeat, overdue
monitor or agent cycles, unsuccessful enabled monitoring, stale portfolio
snapshots when monitoring is enabled, unsuccessful or stalled agent cycles,
unfinished cycles, unconfirmed submissions and ambiguous cancellations.
Freshness for periodic evidence allows the configured interval plus the
15-minute busy-cycle allowance. A single recent running agent cycle with a
healthy heartbeat is provisionally treated as active; older unfinished
cycles and uncertain writes still warrant investigation. A normal pending
order is not automatically an alert. Disabled optional features are not
expected to produce fresh observations.

Configure the host's existing monitoring system or a cron/systemd timer to
run the command every minute or five minutes, with a bounded command timeout
and alert delivery on nonzero exit (including failure to exec into a stopped
container). Suppress expected startup/maintenance notifications externally;
deduplicate repeated codes and notify on recovery using the monitoring
system. No external destination or credentials are configured by this
application. A zero exit is not proof of current brokerage reconciliation,
successful execution, or absence of external orders. Never automatically
restart or resume trading solely because an alert has appeared or cleared.

## Deployment configuration preflight

Before starting or recreating the service, validate the effective Compose
environment without starting the scheduler:

```sh
docker compose build alfred
docker compose run --rm --no-deps --entrypoint python alfred -m alfred.preflight
```

The probe shares the actual scheduler's configuration parser, including enabled
paper monitoring, AI model settings, optional SEC contact configuration and
paper risk settings. Both paths reject live mode or a live-write flag other
than false. Invalid configuration exits nonzero with a sanitized error;
the scheduler rejects it before acquiring its lock or opening the journal.
The report includes only enabled-feature flags and validation booleans, not
credentials, database paths, model identifiers or contact details.

The probe does not contact providers, create database files, validate model
availability or pricing, check filesystem permissions, or establish brokerage
reconciliation. Compose itself may provision its named volume when running the
one-off container. Successful preflight is a configuration syntax check only,
not authorization to trade. Test connectivity separately and keep paper writes
disabled until the dedicated account and operational controls are verified.

## Local storage preflight

After validating configuration, explicitly test the intended volume from the
same container user and filesystem restrictions as the deployment:

```sh
docker compose run --rm --no-deps --entrypoint python alfred -m alfred.storage_probe
```

The probe requires the configured database's parent directory to exist and
rejects a final-component symlink, hard-linked file, nonregular file or
inaccessible existing target. It creates a private temporary directory
on that filesystem, checks exclusive scheduler lock acquisition and
release, initializes a scratch SQLite WAL database, commits synthetic data,
reads it through a second read-only connection, checks scratch integrity
and removes the temporary directory. The production database and its
lock are never opened or altered. No provider requests occur. A failure
returns a fixed sanitized error and a nonzero exit status.

The result verifies scratch capabilities only, not integrity or availability
of an existing journal, free space for future growth, crash durability,
actual scheduler ownership, host backup validity or brokerage readiness.
Use a trusted local filesystem; do not infer distributed lock correctness
from a same-process test. A forced process kill may leave a private scratch
directory; remove it only after verifying the probe is no longer running.
Configuration-only preflight remains side-effect free.


## AI generation spending diagnostics

The existing operational status command includes an `ai_budget` section:

```sh
docker compose exec -T alfred python -m alfred.operational_status
docker compose exec -T alfred python -m alfred.operational_alerts
```

Amounts are exact USD decimal strings (nine decimal places). For the current
UTC reservation day, `settled_usd` is estimated cost based on confirmed
provider token usage, `unsettled_usd` is the maximum estimated cost still
reserved, and `accounted_usd` is their sum. The current effective daily
cap is rounded down exactly as in the enforcement ledger. Remaining
allowance is clamped to zero. With AI disabled, historical observations
remain visible, but the configured cap and remaining allowance are null.
A missing ledger is not observed, not zero. An initialized empty ledger
reports zero. The report shares a single read-only SQLite snapshot with
other operational evidence, does not initialize a missing ledger, and
never queries provider billing or exposes individual reservations or keys.

The existing alert probe also reports these fixed codes:

- `ai_budget_unobserved`: enabled research has no initialized ledger.
- `ai_daily_budget_reached`: accounted cost meets or exceeds the current
  configured daily cap. A smaller remaining amount can still be insufficient
  for a new request even before this alert fires.
- `ai_budget_unsettled`: prior-day unsettled reservations or more current-day
  unsettled reservations than the one allowed for an apparently healthy,
  recent active cycle. This is a heuristic, not proof of a failed request.
  A request crossing UTC midnight can trigger a transient prior-day alert.
- `ai_budget_clock_rollback`: a reserved UTC day is ahead of the probe's
  clock. Remaining allowance and cap comparison are withheld.

The last two alerts apply even when AI research is disabled. Malformed
ledger evidence fails the probe rather than reporting zero. When research
is enabled the commands use the same model settings parser as the scheduler;
invalid settings return a sanitized failure. Inspect the running container
for its effective configuration; when inspecting a separate historical
database, the current environment may not reflect its previous limits.

An exhausted cap or unsettled reservation is not permission to increase the
cap or edit/delete the ledger. Compare actual provider usage independently
and investigate uncertain calls and clock problems. Local amounts are
estimates, exclude other callers and untracked historical usage, and are
not provider billing or trade readiness verification. No paid API calls
are made by these probes.

## Private operator dashboard

Run `docker compose exec -T alfred python -m alfred.dashboard` to emit an HTML document to stdout. Use the host's usual Docker authorization and a private destination outside the source checkout (see README). The report is a point-in-time read of committed SQLite/WAL state through a read-only connection; it makes no network calls, acquires no scheduler or execution lock, and does not start a server. All text is HTML escaped and the document disallows script and external resources. A missing database or invalid core diagnostics fails with a generic message on stderr and nonzero exit status; discard any incomplete redirected file. Isolated performance/order/history errors are marked unavailable. No credential values, raw provider payloads, account identifiers or broker order IDs are deliberately included. Model-authored text may nevertheless contain sensitive data, so treat all reports as confidential. The heartbeat is a separate local observation, not part of the SQLite transaction. Equity changes are sampled and not cash-flow adjusted; estimated AI costs are not billing. Tables show at most ten recent records, with excerpts and truncation markers. No automatic refresh, public port, trading controls or readiness claim is provided.

## Authenticated web dashboard (opt-in)

Use the `dashboard` Compose profile and secret setup in README. The password file must contain a random 32–128 character ASCII URL-safe token (letters, digits, underscore, hyphen); no default password exists. Keep the secret outside public folders, outside the image build context if using a custom path, and out of backups unless encrypted. Docker Compose file secrets are bind mounts, so check host permissions for UID 10001 rather than relying on Compose uid/mode overrides. Recreate only the dashboard after password rotation. Browser Basic credentials persist until the browser discards them; use a separate browser profile if needed.

The dashboard uses Basic authentication over plaintext HTTP internally. Access only via SSH tunnel or an operator-configured trusted TLS reverse proxy. The supplied host mapping is `127.0.0.1:8089:8080`, not a public port. If Traefik runs in a container, its own loopback is not the Docker host; use a deliberately shared private proxy network and route to the dashboard's internal port 8080 instead. Do not attach an untrusted container to that network. Configure HTTPS, access restrictions (VPN/IP allowlist or stronger identity-aware authentication as appropriate), preserve Authorization to the dashboard, disable caching and ensure request/response logs omit credentials. No labels, public hostname, certificate, or existing Traefik configuration are changed automatically. The stdlib server is single-connection with a socket timeout, intended for trusted low-traffic operator access, not a hardened public HTTP server; use a proxy with appropriate rate/connection limits.

The service mounts the scheduler volume read-only and SQLite opens mode=ro/query_only without immutable mode, so it observes committed WAL state while the scheduler is active. WAL read-only access can fail when sidecars are absent or inaccessible; start the scheduler first, and treat HTTP 503 as unavailable rather than modifying the mount permissions or granting write access. The public-to-private-network /healthz response is only server liveness, not journal readiness. The web dashboard does not claim scheduler heartbeat because its PID namespace is separate. The optional `DASHBOARD_DAILY_BUDGET_USD` is a display-only copy of the configured daily cap; it does not affect generation accounting or enforcement and may become stale. Keep it synchronized or leave it blank. The report is refreshed per authorized request and auto-refreshes in the browser every 30 seconds; it is historical and never fetches providers. Treat the volume and all dashboard contents as confidential. No control actions exist.
The dashboard includes an equity chart with elapsed-time spacing between up to 100 validated committed snapshots, and a latest-snapshot allocation view showing cash, gross and net exposure, signed holdings and equity weights. Up to 1000 positions are supported; all are aggregated before displaying the largest 20. Invalid evidence is marked unavailable. These observations may be stale, are not atomic broker state or cash-flow-adjusted returns, and are not execution authorization. Ratios are omitted when observed equity is nonpositive.

The dashboard now reports bounded local owned paper FIFO gross P&L by symbol and prospective hypothesis version. Missing or ambiguous evidence is explicit; the aggregate is withheld when any local cohort is incomplete or omitted. This is historical gross local accounting, not verified account profit, net returns, or strategy validation. See architecture for coverage limits.

Strategy research effectiveness displays recent simulated replays with benchmark returns and assumptions, recent hypothesis versions, linked held-out results, local gross paper FIFO outcomes and historical model conclusions. Coverage is bounded; invalid evidence is marked unavailable. No cross-strategy ranking or validation claim is made. See architecture for exact limits.

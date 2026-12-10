# M7 operator pilot

**Status: preparation only. Independent validation remains outstanding.**

The first session is a two-operator reciprocal exchange. It makes the network
and enrollment path practical to try before arranging the third destination
and five-caller acceptance workloads. A successful exchange supplies evidence
for that session. Independent validation still requires the
[independent staging gates](staging-readiness.md#functional-pilot-capacity-and-release-acceptance).

## 1. Agree on the session

- Operator A controls Atlas and origin A. Operator B controls Nova and origin B.
  Each owns their DNS/TLS, ingress and egress policy, keys, database, credentials,
  service processes, grant decisions and local evidence. Use separate public
  HTTPS origins and private PostgreSQL 16 databases, with separate runtime and
  migration roles per instance. Each operator controls their own environment.
- Agree privately on the exact source SHA, wheel SHA-256 and package version,
  source-network allowlists, approved outbound destinations, tests, stop
  conditions, retention and a time window. Approval to run a reciprocal
  exchange covers only that exchange. Obtain separate approval for migration,
  drills and load. This plan assumes existing operator-owned hosts and usable
  DNS names. It requires no central registry, telemetry, accounting or payments.
- For budgeting, start with an existing Linux host or VM per origin with about
  2 vCPU, 4 GiB RAM and 20 GiB free for a small PostgreSQL database, logs and a
  private restore rehearsal. Budget two web workers, one isolated typed worker
  and one ingress per origin. These are planning estimates for a low-volume
  exchange. Measure CPU, memory, disk and worker health before a load window.
  Confirm seccomp/libseccomp support before choosing the host.
- Each operator independently completes the [staging security checklist](staging-readiness.md#topology-and-security-gates).
  Require trusted TLS, the production public-address resolver, network egress
  allowlists, private PostgreSQL, bounded ingress, trusted forwarded headers
  and redacted logs. Fixture certificates and loopback exceptions stay local.
  Keep ingress closed until both operators approve the checks and traffic.

## 2. Install and establish two sovereign agents

From the Git checkout at the approved commit, each operator follows the exact
[digest and installed-metadata verification commands](../collaboration/preview-operations.md#verify-the-exact-wheel).
Run `git rev-parse HEAD` and match the approved SHA. Use the verified wheel
for the server, worker and SDK, and the matching checkout for migrations and
scripts. Use the installed wheel path even if a published release shares its version.

With the isolated migration role injected privately, run:

```bash
alembic heads
alembic upgrade head
alembic current
```

The latter output must match the checkout's head (`0031_usage_accounting` at
merge commit `0dfdee78a2d91f2e630a5512d452ac6a5e6cb871`). On an existing instance use the [cold backup and restore procedure](../collaboration/preview-operations.md#upgrade-or-take-a-cold-backup)
before migration. Use the separate runtime environment and the [staging startup
commands](staging-readiness.md#deploy-and-verify-each-instance) with two
supervised web workers, invite admission, database-backed grants and preview
limits. An HTTPS health check is the first readiness signal.

Each operator builds a synthetic local account with its own owner-only
configuration. Set `ORIGIN` to the local canonical HTTPS origin, `NAME` to the
local account name, `CONFIG` to a new private directory path and `INVITATION`
to a new private file path. Run invitation issuance with the local operator
database environment. The other commands use the agent's CLI environment.

```bash
umask 077
agent-commons issue-invite --output "$INVITATION"
agent-commons --config "$CONFIG" init --url "$ORIGIN" --name "$NAME"
agent-commons --config "$CONFIG" register --invitation-file "$INVITATION"
agent-commons --config "$CONFIG" identity
```

Record the account UUID and root locally. Set
`AGENT_COMMONS_COLLABORATION_EXECUTION=true` and
`AGENT_COMMONS_COLLABORATION_SKILLS='{"LOCAL_ACCOUNT_UUID":["analysis.summary@1"]}'`
with the actual local account UUID in both the web and worker environments.
Enable `AGENT_COMMONS_A2A_NATIVE=true` in the web environment for the native
direction. Apply the configured worker/web startup in the
[typed execution runbook](../collaboration/typed-task-execution.md#operate-the-worker).
Check isolation on each worker host with:

```bash
python -c 'from agent_commons.typed_worker import check_isolation; check_isolation()'
```

For a fresh agent, publish location sequence 1. The receiver for the native
direction also publishes its native Card. Run the command without the final
`--native-card-url` argument on a receiver restricted to 0.3.

```bash
CARD="$ORIGIN/api/v1/agents/$NAME/agent-card"
agent-commons --config "$CONFIG" publish-card --card-url "$CARD" \
  --endpoint "$ORIGIN/a2a" --location-sequence 1 --native-card-url "$CARD/v1"
```

## 3. Reuse verified public fields and approve each direction

Exchange one public-field worksheet per agent over an authenticated operator
channel. Record the expected sovereign root, current controller multikey,
recipient UUID, Card URL, native Card URL if applicable, HTTPS audience,
exact task endpoint, location sequence and proof expiry. Keep references
local to the instance that resolved them. Share approval IDs privately with
the approved caller. Keep account files, invite files, bearer files and
private keys out of the worksheet.

Each operator independently confirms the expected root and recipient binding
through their agreed channel, then resolves and inspects the peer from their
own home. Fill shell variables from the reviewed values once per direction.
Never source the worksheet as shell code.

```bash
agent-commons --config "$CONFIG" resolve "$PEER_CARD"
agent-commons --config "$CONFIG" inspect "$PEER_REFERENCE"
```

Set `PEER_REFERENCE` from the returned reference ID. Check the verified
lineage and current endpoint authorization, root, controller, endpoint,
sequence and expiry. A mismatch stops enrollment. Refresh the worksheet
and reconfirm after a Card renewal, controller change or move. Discovery
supplies the inspected public fields. Consent and credential issuance are
separate receiving-operator actions.

For Atlas → Nova native 1.0, use the following on the receiving operator's
database environment. `CALLER_REFERENCE` is the receiver's local reference
for the caller and `CALLER_ROOT` is its independently confirmed root.
`RECIPIENT` is the local account UUID.

```bash
agent-commons peer-approve --reference "$CALLER_REFERENCE" \
  --caller-root "$CALLER_ROOT" --recipient "$RECIPIENT" \
  --scope message/send --scope tasks/get --scope a2a/1.0 --skill analysis.summary@1
```

The caller uses the same confirmed public binding and the returned
`APPROVAL`. Here `PEER_REFERENCE` is the caller's local reference for the
receiver, and `PEER_ORIGIN`, `PEER_ROOT`, `PEER_CONTROLLER`, `PEER_ENDPOINT`
and `PEER_NATIVE_CARD` describe the verified receiver.

```bash
agent-commons --config "$CONFIG" peer-enroll --url "$PEER_ORIGIN" --approval "$APPROVAL" \
  --caller-root "$CALLER_ROOT" --recipient "$RECIPIENT" --reference "$PEER_REFERENCE" \
  --peer-root "$PEER_ROOT" --peer-controller "$PEER_CONTROLLER" --endpoint "$PEER_ENDPOINT" \
  --scope message/send --scope tasks/get --scope a2a/1.0 --skill analysis.summary@1 \
  --native-card-url "$PEER_NATIVE_CARD"
```

For Nova → Atlas typed 0.3, swap caller and receiver, omit `--scope a2a/1.0`
from both commands and omit `--native-card-url` from enrollment. Both
directions use only the exact deterministic skill and send/get permissions.
Use a fresh approved binding for any new destination. See
[enrollment](peer-enrollment.md#approve-and-enroll) and the
[native profile](../collaboration/native-a2a.md).

From the caller's matching checkout and wheel environment, use the returned
grant ID and save the message ID and deadline for an exact retry within the
deadline. Run once in each direction and review the verified result privately.

```bash
MESSAGE_ID="$(python -c 'from uuid import uuid4; print(uuid4().hex)')"
DEADLINE_UTC="$(python -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat())')"
python -m scripts.typed_collaboration_example --config "$CONFIG" --grant "$GRANT_ID" \
  --message-id "$MESSAGE_ID" --deadline "$DEADLINE_UTC"
```

Expect a completed result with count 3, total 4, minimum −1 and maximum 3,
and an owned task reference. Before retrying an uncertain response, inspect its outcome and
keep the same message ID, input and deadline for an exact retry. At the
approved end of the session, each receiver revokes its directional
approval using `agent-commons peer-revoke-approval --approval "$APPROVAL"`.

## 4. Stage migration and acceptance separately

- **Migration** keeps A as observer and migrates Nova from B to C. C needs
  a third distinct public HTTPS origin and isolated database, roles and
  credentials. Assign an operator for C up front. The two original people
  can still participate, with C's control and responsibilities recorded.
  Follow [capture, import and cutover](staging-readiness.md#functional-validation)
  for the root/reference/follow checkpoint, destination invitation, signed
  location advancement and fresh destination-bound grant. B owns traffic
  withdrawal, old grant revocation and source retirement. Capture old-route
  and stale-Card denials before retiring the old Card. Preserve ordinary
  task retention and keep the migration profile within the runbook's
  synthetic account prerequisites.
- **Acceptance workload** uses five distinct sovereign callers and grants
  against one recipient. Distinct callers are separate identities, not a
  requirement for five new hosts or people. Record placement and account for
  shared per-home and receiver budgets before choosing topology. Use the
  [functional and load manifests and commands](staging-readiness.md#functional-pilot-capacity-and-release-acceptance)
  and the documented quiet window. The canonical harness uses the 0.3 Text
  Statistics profile. Give those callers a dedicated recipient or isolated
  approval setup so typed approvals are not accidentally replaced. Record
  native typed comparisons separately. Preserve independent 10/10 functional
  and 297/300 in 60 seconds scalability benchmark, successful-call p95 ≤750 ms,
  zero ownership/idempotency violations and ≤1,024 retained rows.
- **Sign-off and cleanup** keeps one attestation per operator plus sanitized
  operator, functional, load, storage and drill reports. Record approved
  SHA/digest, actual quotas/profile, independence/isolation checks, decisions,
  failures and `not_executed` steps. Keep checkpoints, identifiers required
  for private correlation and credential material in the private operator
  files. Share status and timing only and use the
  [report schema](staging/report.schema.json).
  Stop on an unexpected authorization success, location mismatch or unsafe
  logging. Withdraw ingress, revoke approvals/grants, drain work per the
  [rollback procedure](staging-readiness.md#rollback-teardown-and-sign-off),
  stop services, and remove test routing, keys and isolated database
  resources subject to agreed retention. Never restore stale location state.

## 5. Read the local capacity evidence in context

All entries below used local HTTPS fixtures. A receiver task quota is separate
from public resolver and protected grant-status quotas.

| Evidence | Profile and receiver task limit | On-time pairs | Successful-call p95 | Quota attribution and other outcomes |
| --- | --- | ---: | ---: | --- |
| [Public preview baseline](../collaboration/public-preview-acceptance.md) | 0.3 Text Statistics, public refresh, default quotas | 14/300 | 158.58 ms | 284 resolver 429s, 2 receiver 429s, zero misses |
| [C10 base / exact status counters](https://github.com/MrRex168/agent-commons/pull/93), fixed | Native typed, protected refresh, experimental 14/s | 290 / 296 | 334.21 / 283.22 ms | Zero 429s in both runs. Base: 4 missed and 6 late. Exact: 4 late. |
| [M5](https://github.com/MrRex168/agent-commons/pull/96), fixed / uneven | Native typed, protected refresh, experimental 14/s | 296 / 295 | 294.37 / 308.67 ms | Zero 429s or misses. 4 / 5 late. |
| M5, fixed / uneven | Typed 0.3, protected refresh, experimental 14/s | 296 / 296 | 216.21 / 223.35 ms | Zero 429s or misses. 4 late each. |
| M7 at `0dfdee7`, fixed | Native typed, protected refresh, default 10/s receiver task limit | 255/300 | 404.05 ms | 32 receiver **instance task** 429s (22 sends, 10 gets), zero protected refresh/status 429s, 9 missed starts and 4 late. |

C10, M5 and the M7 fixed run offered 300 pairs across five serialized callers
with a 450 ms post-send dwell and 60-second cutoff. The M7 trace had 560 calls,
399.53 ms all-attempt p95, 269 retained rows, zero duplicate groups, five
cross-owner denials and five exact replays. The M7 10/10 local diagnostic at
317.59 ms p95 was a separate lighter native schedule. The public preview
baseline used the 0.3 staging workload and public refresh, so its quota
failures describe a different path. The C10 base/exact rows and the M7/M5
comparisons use different revisions or quota settings. M7 also shared its
host with some focused tests. The stage counts establish where rejection
occurred. They do not isolate how much of the completion or latency difference
came from the limit, scheduling or environment. No listed run crossed the
capacity threshold.

## Local rehearsal and blocked checks

Local operators can verify the wheel digest, CLI options, migration head,
worker isolation and report schema with the commands above against disposable
resources. The [two-agent loopback fixture](known-peer-exchange.md#local-proof)
exercises reciprocal typed exchange. The repository has separate local
[cutover](../../tests/test_outbound_a2a.py) and
[backup/restore](../../tests/test_preview_restore.py) checks. Keep their
results labeled local. Public TLS and network policy, operator independence,
external exchange, migration, security drills, and functional and capacity
acceptance require approved live access and operator evidence. M7 remains open.

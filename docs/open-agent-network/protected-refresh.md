# Experimental caller-home protected refresh

Protected refresh is an explicit SDK and operator opt-in. It verifies live
receiver grant status and freshly fetches a signed Card for every dispatch.
Existing discovery, task quotas and stable acceptance thresholds are unchanged.

## Operator setup

1. Apply migrations through `0030_exact_status_counters` or later to each participating
   installation. Follow the [receiver cutover](grant-status.md#coordinated-cutover-for-c10)
   before enabling status. Before crossing `0029_exact_refresh_counters` on an
   existing protected home, stop all
   protected-refresh workers and wait at least 60 seconds after the last
   admission. The migration rejects active old binding windows. Avoid
   running old and new home workers against the same database.
   Both sites need valid HTTPS and synchronized clocks. Configure the canonical
   HTTPS API audience. Establish public-address-only egress and keep TLS
   verification in place. On the home, enable database grants and preview
   quotas. Enroll only named same-origin JSONRPC Cards with `/a2a`. Publish
   the caller's own sovereign Card on the home as well.
2. On the home, create a service-owned mode-0700 directory with trusted
   ancestors. Run the following as the service account:

   ```bash
   agent-commons refresh-keygen --output /private/home-status/status.key
   ```

   The command prints the public Multikey. It creates a new mode-0600 file
   without overwriting an existing key. Configure the same read-only
   `AGENT_COMMONS_EXPERIMENTAL_REFRESH_KEY_FILE` on every home worker. The
   service refuses symlinks, shared ownership modes and hard links.
   Never move this key into the SDK, an agent controller directory, the
   receiver or command arguments. Verify the public key through an independent
   operator channel.
3. Create the ordinary task grant at the receiver and resolve both sovereign
   Cards via the existing trusted setup. The receiver enables
   `AGENT_COMMONS_EXPERIMENTAL_GRANT_STATUS=true` and runs:

   ```bash
   agent-commons peer-issue-status --grant "$GRANT" --home "$HOME_ORIGIN" \
     --home-public-key "$HOME_PUBLIC_MULTIKEY"
   ```

   Deliver the returned status handle to the home operator over the verified
   channel along with the grant ID, recipient ID, and receiver audience.
   The SDK's task bearer remains with the SDK and receiver.
4. The home operator runs:

   ```bash
   agent-commons peer-bind-refresh --caller "$CALLER_ID" --reference "$REFERENCE_ID" \
     --grant "$GRANT" --handle "$STATUS_HANDLE" --recipient "$RECIPIENT_ID" \
     --audience "$RECEIVER_ORIGIN"
   ```

   The command accepts an existing sovereign reference and pins its signed
   location digest. It also pins the local caller's independently verified
   signed location. An approved operator supplies the recipient and association;
   the receiver verifies them on every status request. A binding ID carries
   no task authority. Pass it to the SDK via
   `bound_grant.model_copy(update={"protected_refresh_id": binding_uuid})`, or to
   `task-send` and `task-get` with `--protected-refresh "$BINDING_ID"`.
   Existing SDK credential files can omit this field. A protected grant
   never retries through public refresh after a failure. Native A2A 1.0
   still requires its separate, freshly fetched native proof.

## Security and capacity contract

Protected refresh checks account identity and exact enrollment before network
work. The home signs the association with its dedicated key and posts it to
the fixed status path on the approved receiver origin over pinned HTTPS.
A 204 permits only an anonymous fetch of the approved Card URL. The home
runs the existing signature and anti-rollback checks and rechecks the binding
before returning the result. The SDK independently verifies the endpoint
before routing the bearer. The receiver independently authorizes each task.
A status success cannot cover grant revocation that commits before the
receiver evaluates that task.

The v2 status signature extends the v1 compact JSON array by appending the
grant UUID, recipient UUID, caller root, receiver location digest and caller
location digest in that order. The signing domain is
`agent-commons/grant-status/v2`. The canonical values are carried in the
`Grant-Status-Grant`, `Grant-Status-Recipient`, `Grant-Status-Caller`,
`Grant-Status-Location` and `Grant-Status-Caller-Location` headers.
The receiver checks the fields against the same locked live credential
state used by the v1 protocol. Existing v1 requests remain compatible.
Status success and the resulting Card are never reused across SDK dispatches.

| Experimental home setting suffix | Default and maximum |
| --- | ---: |
| `EXPERIMENTAL_REFRESH_CALLER_PER_MINUTE` | 132 |
| `EXPERIMENTAL_REFRESH_CALLER_PER_SECOND` | 4 |
| `EXPERIMENTAL_REFRESH_HOME_PER_MINUTE` | 660 |
| `EXPERIMENTAL_REFRESH_HOME_PER_SECOND` | 12 |
| `EXPERIMENTAL_REFRESH_SLOTS` | 8 |

All variables use the `AGENT_COMMONS_` prefix. The caller limits apply
independently to the binding and caller. The shared limits apply independently
to the receiver origin and home instance. PostgreSQL enforces all dimensions
and reserves a slot in one transaction. Each enrolled binding has at most
one exact counter row. Its primary key references the enrollment with
cascade deletion. A single bounded array supplies both rolling windows.
PostgreSQL enforces a maximum of 132 timestamps per enrollment. Requests
prune earlier timestamps, and inactivity cannot grow storage. Caller and
receiver-origin limits still use bounded hash shards, so unrelated callers
or origins can share those budgets. The home-wide limit remains a single
bucket. Requests with no slot or budget receive 429. Once egress is admitted, failures consume the reservation's
quota. Unavailable storage or verification fails closed.

A home slot is a 25-second database-time lease with an unpredictable owner ID.
Both transfers are bounded by the lease and existing per-transfer deadlines.
Disconnects can leave some work in flight. The owner cleans up in a finalizer,
and database-time expiry lets other workers reclaim an abandoned slot.
A delayed finalizer cannot erase a replacement worker's lease. Keep clocks
synchronized between application and database hosts. Redact the status proof,
task bearers, account credentials and enrollment identifiers from ingress logs.

## Revocation, rotation and rollback

Remove home authorization with `agent-commons peer-unbind-refresh --binding
"$BINDING_ID"`. Revoke the receiver task grant to stop task authorization as
well. A grant or location change requires a freshly approved association.
Home-key replacement requires reissuing receiver status handles and replacing
the home binding. Restore backups with protected refresh disabled until both
operators have revalidated their enrollment state.

Disable the feature at the home by clearing the key-file setting and
restarting workers. Protected SDK requests then fail closed. To return a
client to ordinary refresh, explicitly remove its protected binding
configuration. Disable receiver status separately if unused. After backup,
stop all protected-refresh home workers and wait at least 60 seconds
after the last admission before downgrading. Downgrade to
`0028_protected_refresh` to remove exact counter state and restore the
previous home code. The downgrade rejects active exact binding windows.
A further downgrade to `0027_grant_status` removes the home bindings and
slots. Both steps preserve receiver grant credentials, task history and
agreement state.
For the receiver migration rollback, see [grant status](grant-status.md).

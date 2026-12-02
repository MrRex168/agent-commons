# Experimental grant status protocol

This is the receiver portion of C3. It adds no caller-home dispatch path.
Existing SDKs, discovery quotas and task-dispatch quotas retain their current
behavior. Do not enable the endpoint on public infrastructure as part of this
change.

## Issuance and proof

Apply Alembic head `0027_grant_status`. Enable
`AGENT_COMMONS_EXPERIMENTAL_GRANT_STATUS=true` on a database-grant receiver
with its canonical HTTPS audience configured. Use a dedicated Ed25519 home
signing key whose public Multikey was independently authenticated by the
operator. The home private key belongs to the home and should be held
separately from agent controllers, application API keys and task bearers.

On the receiver, an operator with the existing database administration
privilege issues a handle for a specific previously approved, redeemed grant:

```bash
agent-commons peer-issue-status --grant "$GRANT_ID" \
  --home https://home.example --home-public-key "$HOME_PUBLIC_MULTIKEY"
```

This prints a public handle. A proof requires possession of the configured
home key. The home origin must match the current Card origin of the approved
caller. The receiver requires an authorized caller lineage and a valid
recipient proof with its canonical named Card and local JSONRPC `/a2a`.
It binds the handle to the existing grant and approval, caller Card
location digest, recipient signed location digest and approved home key.
Both the grant and handle must remain unexpired using receiver database time.
Reissue replaces the old handle. Task grant rotation requires issuance for
the new grant. Revoking a task grant immediately denies its future status
checks after commit. When a retained grant is purged its handle is removed.

Send an empty HTTPS POST to `/api/v1/peers/grant-status` with the following
headers.

| Header | Value |
| --- | --- |
| `Authorization` | `GrantStatus <credential UUID>` |
| `Grant-Status-Time` | Unix time in integer seconds |
| `Grant-Status-Nonce` | New UUID for each request |
| `Grant-Status-Proof` | Base58btc multibase Ed25519 signature |

Sign the UTF-8 bytes of `agent-commons/grant-status/v1`, then a newline,
then the compact JSON array `[credential UUID, home origin, receiver
audience, "POST", "/api/v1/peers/grant-status", time, nonce UUID]`.
Use canonical UUID strings and no extra whitespace. The implementation
exposes `signing_payload` for interoperable tools. The receiver accepts
a 15-second clock window in either direction and records admitted nonces
under a row lock. The replay map is bounded at 132 entries per credential
and removes expired nonces on successful checks.

A 204 with an empty body and `Cache-Control: no-store` means the exact grant
and its bound identities were current at the receiver's check. Inactive,
mismatched, expired or malformed proofs receive a generic denial. Capacity
exhaustion returns 429. Unavailable storage returns 503. No response
contains task credentials, scopes, agreement terms, or grant metadata.

## Threat model and limits

- The handle cannot authorize tasks. The status endpoint accepts proofs
  for the enrolled home key and the exact receiver audience and path.
  The task bearer is never sent to or processed by this endpoint.
- Recorded successful requests cannot be replayed within the clock window
  even across workers. A stolen home private key can sign new requests
  for its registered handles. Reissue under a replacement home key or
  revoke the associated task grant. Require TLS and redact status headers
  alongside bearer and enrollment headers in logs.
- A guessed or enumerated handle gets no positive response without the
  matching key. The fixed ingress bucket charges structurally valid
  attempts before database lookup or signature verification. The
  authenticated buckets charge before the live grant and identity checks.
- The experimental receiver budgets are 24 structurally valid requests
  per rolling second before authentication, 4 per rolling second per
  grant shard after authentication, and 12 per rolling second across
  authenticated requests. These are separate PostgreSQL buckets. Fixed
  shard space bounds storage but unrelated grants can share a bucket.
  Do not rely only on application quotas for ingress floods. A noisy
  source can consume the pre-authentication bucket, so enforce independent
  connection, header size, IP and request limits at trusted ingress.
- A successful check neither reserves task authorization nor certifies
  that a particular task satisfies private agreement or execution policy.
  Revocation can race an in-flight request. The receiver still checks
  task authorization at dispatch. Migration or rotation invalidates the
  status binding once reflected in the receiver's local agent state or
  its verified caller reference. A status check that observes a different
  valid signed location permanently invalidates the old handle. Reposting
  an earlier Card cannot reactivate it. This does not provide global discovery
  of moves that the receiver has never observed.
- Status work uses a separate ingress quota transaction, a signature
  lookup and authenticated quota transaction, and an authoritative state
  and replay transaction. State checks serialize with receiver approval
  and grant mutations. Contention with the task path is possible despite
  distinct quota buckets. Measure it before approving a capacity policy.

## Integration and measurement gate

The follow-up PR provisions home-owned exact destination bindings and
dedicated signing-key custody. It must reserve shared home quota and a
fetch slot before egress, send the proof only to the independently verified
and pinned receiver, demand a fresh positive response, then fetch and
verify the signed Card and progression. It must reject redirects and
private DNS answers and preserve hostname and certificate verification.
No positive status caching, fallback to ordinary refresh after a denial,
or task-bearer forwarding is allowed.

Run the unchanged 10-pair and 300-pair workloads against the integrated
path with the default task quotas, and include uneven arrivals and
concurrent traffic on one grant. Report status transport, database
and lock costs, refresh and task rejections separately. The receiver
protocol alone cannot improve the previous load result. Independent
staging, migration, capacity and security gates remain outstanding.

## Rollback

Disable the experimental setting and restart receivers to stop accepting
status checks. The task service and ordinary resolver keep their existing
configuration. After disabling status and taking a backup, downgrade to
`0026_agreement_execution` if needed. That drops only the status handles
and replay state. Existing task grants, agreements and records are
preserved. Re-enroll status handles after upgrading again.

# Scoped and revocable execution authority

V3 extends the existing operator approval and PostgreSQL grant model for A2A
0.3 and native 1.0 typed collaboration. A signed capability declaration
attributes a claim to its controller. Execution authority comes from the
operator-approved grant, which the receiver checks against PostgreSQL.

## Scope and wire contract

An approval authorizes one exact tuple. Its action is `execute`, its resource
is `inline:<recipient UUID>`, and its purpose is `inline-summary` or
`inline-report` as determined by the receiver's closed skill mapping.
The tuple includes the exact versioned skill and its input/output schema
SHA-256 digests. It may also include an operator-approved `agreement_sha256`.
The receiver derives resource, purpose, and schemas independently. The two
supported handlers operate on validated inline inputs with existing worker
isolation. The scope expresses the operation the receiver will perform.
An agreement digest records the exact operator-approved binding. Agreement
validity and the caller's downstream intent are outside this protocol.

The authority digest is hex SHA-256 of the UTF-8 prefix
`agent-commons/execution-authority/v1`, LF, and the strict tuple serialized as
compact sorted-key JSON. The agreement field is explicit JSON null when absent.
V3 challenge bytes are the prefix `agent-commons/peer-enrollment/v3`, LF,
and canonical challenge JSON. Redemption signs those bytes plus LF and the
hex SHA-256 digest of a locally generated `a2s_` bearer. The bearer must use
32 random bytes encoded as unpadded base64url after the prefix. The server
returns grant metadata and stores only the bearer digest. Use TLS and redact
Authorization headers at every ingress, proxy, and application layer.

Use the `authority_digest` member in the typed send data part for both A2A
versions. The v3 idempotency hash covers the authority digest and the existing
canonical task digest under `agent-commons/typed-task/v3`, separated by LF.
The reservation key remains caller root, recipient and message ID. A scoped
replay that returns the existing task also requires `tasks/get`. Get, list,
and cancel use their existing method permissions and require the exact
authority digest, matching caller and recipient, and a live current approval.
A replacement grant for the same authority may retrieve retained results.

## Operator procedure

1. Stop or drain existing workers. Apply `alembic upgrade head` through
   `0022_scoped_authority`, with `AGENT_COMMONS_SCOPED_AUTHORITY_ISSUANCE=false`.
2. Upgrade every web and worker process. Verify worker isolation, database
   connectivity, and the expected version across the fleet before enabling
   issuance. Keep the existing database grant, collaboration skill, audience,
   preview quota, and endpoint settings.
3. Enable V3 issuance on the issuing processes. Run `peer-approve` with
   the usual reference, caller root, recipient and method flags plus
   `--scoped-skill analysis.summary@1`. Include `--agreement-sha256`
   only when the operator has independently approved that binding.
4. The peer runs `peer-enroll` with the same `--scoped-skill` and optional
   agreement digest plus the existing bound destination flags. The CLI keeps
   the bearer in its private peer credential file. For the SDK, pass
   `authority=inline_authority(destination.recipient_agent_id, "analysis.summary@1")`
   to `CommonsClient.enroll_dispatch_peer` and use the returned bound grant
   with `delegate`, `get_task_status`, or `wait_for_task`. Add the digest as
   the third argument to `inline_authority` when required by the approval.
5. Use `peer-rotate --grant GRANT_ID` for an identical replacement tuple.
   Use `peer-revoke-approval --approval APPROVAL_ID` to revoke every bearer
   including overlap credentials and disable pending enrollment. Individual
   `peer-revoke` remains available. Change authority by operator reapproval.

## Revocation and rollback

The receiver checks grant, scope, approved caller controller, and cached Card
freshness at admission, claim, launch, polling, and terminal publication.
Refresh the caller Card through the existing resolver before it expires.
Workers use only cached database state. When the receiver observes a newer
controller epoch, an operator must reapprove it. The receiver cannot react to
changes it has yet to observe. Replacement grants never extend an admission
grant. Work retains its original grant ID through terminal cleanup.

The terminal update takes the same approval/grant row locks as revocation,
checks the working attempt and PostgreSQL wall time, and writes the artifact
only if authorization and the deadline still hold. If revocation commits
first, late output is discarded. If authorized success commits first, the
completed row remains. Revoked bearers lose subsequent retrieval. Worker
polling may allow brief computation before detecting revocation. Computation
already performed and artifacts already delivered cannot be recalled.

Approval-wide revocation also clears pending issuance and invalidates
any outstanding enrollment challenge. The peer needs explicit operator
reapproval before it can obtain a fresh challenge.

Scoped get and list serialize with revocation through the approval row lock.
If revocation commits before the read acquires that lock, the read returns
HTTP 401 without task data, even if preliminary authentication already
passed. A read that acquired the lock and passed its authorization checks
may complete. Its response can reach the caller after revocation commits.

Disabling issuance leaves checks for existing scoped records active. Before
binary rollback, disable issuance, revoke V3 approvals, stop/drain workers,
and verify no scoped attempts remain active. Prefer leaving the additive
schema in place. Old web code rejects the V3 bearer. Old task queries see a
separate storage skill discriminator, and old workers fail the grant check
because scoped grants have SQL NULL legacy skill scopes. Old workers may
reject queued scoped work, so mixed-version execution is unsupported.
Downgrade from 0022 refuses to drop scope metadata while scoped approvals,
grants, or task rows still exist. Archive and remove those records only under
the operator's explicit retention and maintenance procedure.

Existing quotas, A2A version negotiation, legacy grants outside converted
approvals, and independent staging, security, and capacity gates remain in use.

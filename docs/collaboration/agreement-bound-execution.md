# Agreement-bound V3 execution

Agreement enforcement is opt-in. Apply migration `0026_agreement_execution`
and upgrade the web and worker processes together. Enable
`AGENT_COMMONS_AGREEMENT_EXECUTION=true` on both. The existing typed
execution, scoped issuance and peer enrollment settings still apply.

1. Accept the exact bilateral revision using the
   [private lifecycle](agreement-lifecycle.md). Its caller reference and
   recipient Card must already be independently accepted and current.
2. Use the existing operator approval flow with
   `--scoped-skill analysis.summary@1 --agreement-sha256 "$DIGEST"
   --require-agreement`. Enrollment continues to use the scoped skill and
   digest options. `--require-agreement` is an operator flag on
   `peer-approve` only. The server stores the binding separately from the
   existing authority JSON. An accepted head may be enrolled before
   activation so migrated revisions can present the required fresh grant.
3. Activate the exact digest. Send tasks using the existing bound SDK,
   A2A 0.3 or native A2A 1.0 JSON-RPC contract. No agreement documents,
   signatures or new wire fields are sent with task submissions.

The agreement must match the recipient, caller, audience, skill, schema
digests, purpose, resource and exact authority. Fresh admission, claim,
worker launch, worker polling and terminal publication check the active
head and its verified identity and location bindings using PostgreSQL state
and time. Publication uses the original grant and attempt. A revoked,
expired, superseded, missing or locally stale revision cannot admit new
work or publish an unpublished result. A storage error fails closed.
The server holds no positive authorization cache and performs no new
network fetch on the task path. Unobserved remote changes remain bounded
by existing verified proof expiration and the dispatch refresh policy.

The negotiated input and output byte limits use canonical JSON for the
validated skill objects. The request deadline must fit the active agreement
and signed endpoints. The execution window begins at database claim time,
includes worker startup, and is capped by the task deadline, agreement
expiry and negotiated wall duration. The worker also caps its local
monotonic timer. Receipt staging must finish within the runtime window.
Local signing may occur afterward while the original task, grant and
agreement are still valid. Receipt finalization rechecks the fence and
output size before atomically publishing.

## Locks and compatibility

The existing task table lock is acquired first when required. Find the
grant association without row locks, then lock **agreement head → exact
approval → caller reference → grant → local identity → local Card profile
→ task row**. Under these locks recheck the association and current state.
Agreement lifecycle writes take the head first without a task table lock.
Grant revocation takes only its existing approval/grant locks. Receipt
publication and lifecycle changes serialize on the head. A publication
which commits first remains historical evidence. If revocation or
supersession commits first, publication fails. Actual child launch has an
unavoidable interval after its transactional check. The existing isolated,
side-effect-free worker is rechecked while running, and final publication
is authoritative.

Each caller/recipient pair can have its existing unbound approval and
separate exact agreement approvals. The same agreement digest cannot be
issued simultaneously as a digest-only and enforced approval for the
same pair. The existing bearer, scope and owner namespace remain in force.
An unchanged terminal retry is a historical read. Completed tasks and
signed receipts remain readable under their existing credential, ownership
and retention rules. New task admission and unpublished work require a
current active binding. Disabling the setting denies agreement-required
execution while preserving legacy and pre-existing digest-only semantics.

The database rejects protected task inserts and updates from older
processes. It also prevents rewriting protected task provenance.
This guard is a mixed-version safety fence, not a supported deployment mode.
Stop old writers, drain, migrate, and then start matching web and worker
builds. An empty migration can downgrade. Downgrade refuses to remove
required approvals or protected task provenance. Retain the additive
schema for a reviewed binary rollback, or restore a pre-upgrade backup.

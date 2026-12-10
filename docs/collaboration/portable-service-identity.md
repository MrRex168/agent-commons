# Portable service identity and the RC1-A execution fence

RC1-A defines an experimental offline evidence contract and reserves a database binding for
it. Custom execution remains disabled. There are no routes for live portable
agreements, approvals, grants, reservations, or receipt publication. The
portable approval and grant documents carry identity and scope, and contain
no bearer. Existing built-in agreement, authority and receipt signatures
continue to use their original formats.

## Evidence contract

| Document | Binding |
| --- | --- |
| Service descriptor | Provider sovereign root, service identifier and revision, exact artifact SHA-256, exact input and output schema digests, resource limits and required isolation profile. No URL, import name, command, or package installation instruction. |
| Bilateral agreement | Parties and controller epochs, recipient, canonical HTTPS audience, location sequence, time and negotiated limits, and descriptor digest. Caller and executor sign distinct role domains over the same terms digest. A successor can name its predecessor. Offline attribution does not select an active head. |
| Approval and grant | Approval binds exact agreement and descriptor, send/get scope and expiry. The grant binds approval digest, grant identifier, issuance and expiry. |
| Reservation and attempt | Reservation binds exact grant, task and message identifiers, input digest and deadline. The attempt binds the reservation and attempt identifier, plus the claimed start time. |
| Receipt | Provider controller signature commits to exact attempt, output digest, completed outcome and preparation time. The attempt digest transitively commits to every upstream document and the immutable artifact digest. |

A provider signature authenticates the claim. The approval, grant and attempt
documents are covered by that signature through their digests. The signature
does not attest that they were issued, reserved or committed by PostgreSQL,
that any executable ran, or that authorization is still active. Recipients
should compare the bundle identifiers to independently retained request and
grant context before accepting it as evidence for their own request.

The wire protocol is `version: 1` for these **new domains**. Hashes are
SHA-256 over the domain, a newline and the encoded document. Signed agreement
roles are separated with `/caller` and `/executor`. Encoding is compact UTF-8
JSON with object keys sorted by Unicode code point, minimal separators and
non-ASCII text emitted directly. There is no Unicode normalization. Numbers
are integers bounded by JavaScript's safe integer range. Wire imports reject
duplicate members and over-depth or over-size documents.

Schemas use a closed structural JSON Schema profile with object, array,
integer, string, boolean and null types. Object schemas declare properties
and set `additionalProperties: false`. The recursive profile excludes
references, regex, combinators, format hooks and executable validators.
Schema documents are capped at 8 KiB each, evidence at 64 KiB and nesting
at 24 levels. Input and output bytes and execution duration are additionally
bounded by the agreement and descriptor. The descriptor binds an artifact's
raw SHA-256. A verifier needs the two schemas and trusted lineage context,
with no need to fetch or install the executable.

## Verify retained evidence

Keep the descriptor, schemas, agreement, approval, grant, reservation, attempt
and signed receipt together. Preserve the original bundle when the service
changes revision. Substituting the newer descriptor or artifact digest into
the old bundle fails verification. The verifier accepts a historical controller
from independently verified lineage and does not look up a current registry or
active agreement. For agreement-only verification, use
`verify_portable_agreement` with the retained descriptor, schemas and both
lineages.

```python
from agent_commons.portable_service import (
    MAX_EVIDENCE_BYTES,
    PortableServiceEvidence,
    verify_portable_service_evidence,
)

with open("portable-service-evidence.json", "rb") as stream:
    evidence = PortableServiceEvidence.from_wire(stream.read(MAX_EVIDENCE_BYTES + 1))

verify_portable_service_evidence(
    evidence,
    caller_lineage=accepted_caller_lineage,
    provider_lineage=accepted_provider_lineage,
    input_data=retained_input,
    output_data=retained_output,
)
```

The SDK module also supplies `sign_portable_agreement` and
`sign_portable_receipt` for controllers signing locally. Signing and verifying
are offline operations. The host never needs a controller's private key.
Keep task payloads and private terms local or disclose them selectively to
authorized verifiers.

## Migration and rollback

1. Follow the [cold backup and upgrade procedure](preview-operations.md).
   Stop state-changing traffic, drain typed work including receipt candidates,
   stop web and worker writers and take a verified backup. Alembic migration
   `0032_portable_service_fence` adds nullable descriptor digests to agreement
   revisions, approvals, grants and tasks. Each has a validated null-only
   constraint in RC1-A. The migration also rejects reserved portable authority,
   skill and receipt markers on legacy paths. Existing rows need no backfill.
2. Confirm `alembic current` reports `0032_portable_service_fence` and that
   the constraints are validated. Restart the reviewed web and worker build.
   Older application SQL can continue operations on built-in rows without the
   new fields. It cannot create or publish a portable binding. No worker role
   may alter or disable constraints.
3. If reverting RC1-A, drain and back up as before, then downgrade to
   `0031_usage_accounting`. The reserved columns cannot contain records, and
   downgrade removes only those columns and their fences. Retain offline
   evidence for historical verification. A rollback from an eventual RC1-B
   schema needs its own drain and historical retention or backup policy.

## RC1-B handoff

Replace the null-only fence in a separately reviewed migration. Require
cross-table equality of the portable descriptor and agreement bindings on
approval, grant and reservation. Snapshot the attempt and validate artifact
bytes against the descriptor before launch. Lock and recheck the current
operator approval, grant, agreement, time, artifact and attempt before
publishing, inside the existing scoped publication transaction. Deny old
writers and executors with a separate version fence. Keep the portable task
states outside legacy claim paths. Preserve idempotency across both A2A
profiles and make service upgrades require explicit new agreements and
approvals. Run the full custom-service demo and tests for mixed versions,
atomic revocation/publication, crash, late results and rollback before enabling
the feature. See the [current release policy](release-readiness.md) for public-release criteria and outstanding independent validation.

# Service descriptors and bilateral agreements, version 1

M3.1 provides offline Python document, signing and verification helpers in
`agent_commons.agreements`. No server route, storage, discovery extension,
automatic negotiation, or task enforcement consumes these documents.
Existing digest-only grants retain their current semantics.

## Documents

| Document | Fields and constraints |
| --- | --- |
| `ServiceDescriptor` | Format version `1`, provider sovereign root, provider-scoped service ID and positive revision, exact `analysis.summary@1` skill, registered input/output schema SHA-256 values, `isolated-inline` execution, and supported limits. |
| `AgreementTerms` | Format version `1`, canonical lowercase UUID string, positive revision, service digest, distinct caller and executor sovereign roots, both controller epochs, canonical HTTPS audience, executor location sequence, exact skill/schema pair, `inline-summary` purpose, `inline:<recipient UUID>` resource, negotiated limits, UTC validity interval, and predecessor digest. |
| `SignedAgreement` | The complete terms object plus the caller and executor Ed25519 base58btc multibase signatures. Each signature covers the same terms digest in its own role domain. |

Limits are positive integer input and output byte counts and a maximum
execution duration in seconds. Service limits are capped by the registered
skill. Negotiated limits cannot exceed the independently selected descriptor.
These fields describe future enforceable terms. This milestone checks
document consistency and does not constrain running tasks.

Validity uses integer Unix seconds and a half-open interval
`valid_from <= now < valid_until` of at most seven days. First revisions
use revision 1 and explicit JSON `null` for `supersedes_sha256`. Successors
advance exactly one revision, bind the exact accepted previous digest,
keep the agreement ID and parties, and cannot roll back controller epochs
or the executor location. A change of audience or recipient requires a
higher signed location sequence.

Treat service descriptors as claims that can be shared without disclosing
private terms. Select the expected descriptor and peer independently.
A descriptor digest authenticates its bytes within the parties' signed
agreement. It supplies neither an independent provider attestation nor an
execution grant. Continue using the existing signed capability and endpoint
authorization mechanisms when obtaining a descriptor from a peer.

## Canonical bytes and signatures

Pass untrusted bytes through the document's `from_wire` helper. Each document
has a 4,096-byte limit and a fixed-depth schema. Reject duplicate JSON members,
unknown fields, missing fields, non-integer numeric representations in integer
fields, unsupported versions and malformed UTF-8. Accepted strings use
restricted ASCII forms. Canonical JSON sorts keys, uses compact separators,
retains explicit nulls and encodes UTF-8. Whitespace and member order in the
input JSON have no effect on the digest. This is the same canonical JSON helper
used by existing authority and capability evidence.

- Service digest is lowercase hex SHA-256 of
  `agent-commons/service-descriptor/v1\n` followed by canonical descriptor JSON.
- Agreement digest is lowercase hex SHA-256 of
  `agent-commons/agreement-terms/v1\n` followed by canonical terms JSON.
- A signer signs the ASCII payload
  `agent-commons/agreement-signature/v1/<role>\n<agreement digest>`. Roles are
  exactly `caller` and `executor`. The wire signature is the character `z`
  followed by base58btc encoding of the raw Ed25519 signature.

See [deterministic vectors](../../tests/test_agreements.py) for concrete
descriptor, agreement and signature values. Use `sign_agreement(terms, role,
key)` in a process controlled by the signer. Exchange only the terms and
signatures. Never pass the private controller key to a server.

## Verification and lifecycle boundary

`verify_agreement_signatures` verifies attribution using bounded, independently
accepted lineage for both parties. It selects the key at each declared epoch
and rejects shared controller keys, a substituted root and role confusion.
Historical attribution does not establish when the signatures were made,
whether a historical key was compromised, or whether the agreement is usable.

`verify_current_agreement` additionally takes the independently expected
service, latest accepted lineages, current verified executor location,
receiver audience and recipient UUID, a timezone-aware clock, and the
independently accepted predecessor (or explicit `None` for an initial agreement).
It checks both current controller epochs, location validity and sequence,
descriptor digest and limits, time window, revision and exact receiver-owned
authority. Supply location from the existing signed endpoint verification path.
Do not accept lineage, expected context, location or predecessor from the
agreement sender without independent verification and progression checks.
The helper performs no network resolution and cannot detect an unobserved
rotation, recovery or migration.

The resulting authority is structurally identical to
`inline_authority(recipient, skill, agreement_sha256=terms.digest())`.
It is a candidate value for comparison with operator policy. Only a separate,
explicit operator approval and a current grant may authorize execution.
Controller changes require fresh bilateral signatures and explicit operator
reapproval. Migration requires a signed successor revision, a new operator
approval and a fresh destination-bound grant. Previously signed documents
remain historical evidence.

Future lifecycle integration must persist the accepted head, prevent competing
successors from activating, enforce negotiated limits transactionally, and
recheck agreement state through admission, execution and result publication.
This milestone leaves existing enrollment, receipts, portable accountability,
quota accounting and dispatch behavior unchanged.

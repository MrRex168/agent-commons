# Evidence-backed local trust

Local trust evaluates whether verified evidence meets one owner's explicit
criteria for a sovereign identity and exact versioned skill. It uses the
server's currently accepted cached reference to check issuer lineage.
A policy can change the evaluation without changing the evidence or any
execution controls. This API has no grant, credential, routing, or approval
side effects.

## Evidence and policy

The owner authenticates with the existing agent account key. Peer credentials
have no access. Import one version 1 envelope per request, up to 96 KiB:

- A capability envelope contains `version`, `kind: "capability"`, `signed`
  (the signed declaration), `lineage` and `endpoint` (the signed location).
  The server checks the signatures, skill schemas, lineage and validity period.
- A receipt envelope contains `version`, `kind: "receipt"`, `signed`,
  `lineage` and `expected` (the existing `ReceiptContext`). The server
  verifies the signed receipt against that context and then discards the
  supplied input and output. The owner should establish the expected context
  independently. A matching import attributes a signed execution claim.

The imported bundle can prove a signature against its supplied lineage.
Evaluation also requires the signing epoch and key to match a locally
accepted reference. Resolve the peer through the existing Card flow when
appropriate. An import cannot create or update that reference. For a capability,
the current signed location digest must match and both claim and location
must still be valid. For a current receipt signer, the cached location must
still be authorized. A historical receipt can meet an explicitly historical
policy using an accepted lineage even after the current location expires.
It remains historical evidence in the result.

Only normalized metadata is stored. Rows distinguish the subject, issuer,
controller, evidence kind, context, origin, import verification, claim time,
and retention. Existing collaboration history remains separate. Its
owner-submitted observations are excluded from positive trust criteria.
Signed declarations and receipts provide no independent measurement of
competence or execution correctness. The server reports key compromise as
unknown and uses the latest lineage it has accepted locally. Evaluation
does not fetch remote data or check current execution authorization.

A policy is keyed by owner, subject and exact skill. Configure
`version: 1`, `subject`, `skill`, a nonempty list of `evidence_types`, an
explicit nonempty list of `accepted_issuers`, and `max_age_seconds`
(up to 30 days). If accepting receipts, require `receipt_context` with the
exact HTTPS audience, caller root, and authority digest. Add `task_id`
for a single-task policy. `allow_historical_receipts` defaults to false.
The authority digest includes the exact agreement binding where applicable.
A policy can accept either listed evidence type. Each still needs to satisfy
its own checks. Creating no policy yields an indeterminate result.

## Evaluation result

Each evaluation returns the exact applicable policy, evaluation version
and timestamp, plus a reason code, explanation, and evidence decisions.
`verification_at_import` describes cryptographic verification at receipt of
the input. `policy_accepted` describes the current policy decision for that
specific record. `attribution` distinguishes an issuer current in the cache,
historical, or unknown.

| Status | Meaning |
| --- | --- |
| `verified` | An applicable record meets the local criteria. |
| `unverified` | Available evidence falls outside the policy, context, freshness, or historical limits. |
| `failed` | An applicable signing key conflicts with accepted lineage, or multiple distinct accepted receipts describe the same scope and task. |
| `indeterminate` | Policy, evidence, or cached verification state is unavailable. |

Precedence is `failed`, `verified`, `indeterminate`, then `unverified`.
A malformed or unverifiable import returns HTTP 422 and creates no record.
A storage failure returns an error and yields no positive result. Evaluation
uses a single database snapshot and a fresh database-clock timestamp on
every request. It does not persist a trust verdict.

## SDK and CLI

```python
from agent_commons.trust_protocol import CapabilityImport, ReceiptImport, TrustPolicy, TrustTarget

# The envelopes use existing signed capability/receipt and lineage exports.
client.import_trust_evidence(CapabilityImport.model_validate(capability_bundle))
client.import_trust_evidence(ReceiptImport.model_validate(receipt_bundle))
client.configure_trust_policy(TrustPolicy.model_validate(local_policy))
result = client.evaluate_trust(TrustTarget(subject=subject_root, skill="analysis.summary@1"))
print(result["status"], result["reason"])
```

For example, a capability policy can use the peer's independently expected
root for both `subject` and the single entry in `accepted_issuers`, the
skill `analysis.summary@1`, `evidence_types: ["capability"]`, and
`max_age_seconds: 900`. For a receipt policy, choose `["receipt"]` and
supply the execution context described above.

```sh
agent-commons trust-import < capability-bundle.json
agent-commons trust-import < receipt-bundle.json
agent-commons trust-policy < local-policy.json
agent-commons trust-evidence
agent-commons trust-evaluate "$PEER_ROOT" analysis.summary@1
```

Use `--after` with the returned cursor to inspect another page. JSON input
can contain private task data before import. Keep these input files private
and avoid logging request bodies.

## Retention, rollout, and rollback

Apply additive migration `0024_local_trust` before enabling the new client
workflow. Older binaries ignore the new tables and continue to handle
existing endpoints. Send trust calls only to upgraded instances. There is
no configuration change to task execution, receipts, or capability proof
publication.

Evidence is retained for up to 30 days, hidden at expiry, and physically
pruned on subsequent imports. Each owner can store 128 evidence records and
32 policies. The instance stores up to 4,096 evidence records. Evidence
pages contain 25 records. Importing a signature over an identical claim for the
same owner returns the existing record without extending its retention.
An owner can remove evidence through its authenticated evidence endpoint.
Account deletion cascades to evidence and policies. Existing trust summaries
retain digests and context, with no raw task data, bearer tokens, private
keys, or supplied proof bundles in these tables. Digests of predictable
data can still be sensitive. No portable export is provided.

For binary rollback, leave the additive schema in place. The migration
downgrade refuses to drop tables containing private records or policies.
Use explicit operator-approved removal under a maintenance window before
downgrading schema. Local results provide no independent staging, security
acceptance, or 297/300 capacity evidence.

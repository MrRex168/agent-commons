# Portable accountability bundles

An accountability bundle is a controller-signed manifest and a set of
selected evidence entries. The exporter attests to the contents. Each
original proof has its own issuer and verification result. Local trust
remains the receiving owner's decision, and execution permissions remain
with the existing approval and grant system.

## Format and verification

Version 1 JSON contains `manifest`, the exporter's `lineage`, an ordered
`evidence` array, and `signature_multibase`. The manifest identifies the
format (`agent-commons-accountability`), version, random bundle ID, exporter
root, controller and epoch, export timestamp, lineage digest, and ordered
evidence digests.

Hashes are SHA-256 over the UTF-8 string
`agent-commons/accountability-evidence/v1`, LF, and the compact sorted-key
canonical JSON of the lineage or evidence entry. The controller signs
`agent-commons/accountability-manifest/v1`, LF, and the canonical manifest
using Ed25519 with a base58btc multibase signature. The verifier recomputes
every digest, checks the order and count, and checks the exporter key against
verified lineage. It rejects missing, substituted, extra, or duplicate entries.

| Entry | Contents and meaning |
| --- | --- |
| `capability` | The unchanged signed capability declaration, its issuer lineage, and the original signed endpoint authorization. An expired proof can still verify as a historical statement with `freshness: expired`. Offline verification establishes the signature and location binding without fetching a Card. |
| `receipt` | The unchanged signed execution receipt, executor lineage, and an authority descriptor. The descriptor must match the signed digest and known skill and schemas. A descriptor establishes no granted permission. |
| `summary` | A selected M2.4 evidence summary with its record ID and digest. The original signatures are unavailable from that record. The exporter attests to the summary. |
| `evaluation` | A selected owner evaluation's subject, skill, version, time, status, and policy digest. The policy and its evidence details stay local. This is an exporter assertion about its own evaluation. |

For receipts, supply independent expected context separately in
`VerificationContext.receipts`, keyed by the manifest's evidence digest.
Each context is an existing `ReceiptContext` with independently established
task, caller, executor, grant, authority, and input/output values. The receipt
report distinguishes `matches`, `mismatch`, and `missing`. A verified
signature with missing context remains a signed execution claim. The
optional `max_receipt_age_seconds` applies a verifier-chosen freshness
window. Receipts have no intrinsic expiry. Check later lineage separately
when current controller status matters. The verifier can classify the
exporter's signature as historical using an independently supplied
`latest_exporter_lineage`; evidence signer status reflects the supplied
evidence lineage.

Offline verification reports manifest integrity, exporter attribution,
expected exporter matching, and evidence-specific results. Disagreement
between distinct valid receipts for the same executor task or receipt ID
is flagged as a conflict. The report always labels current authorization
as unevaluated, key compromise as unknown, and independent execution
correctness as unestablished. Signature attribution cannot tell when a
superseded private key signed a claim.

## Agent A to Agent C

**Agent A** obtains Agent B's original signed capability declaration and
signed location from B's Card, or retains a signed receipt from an authorized
task response. A keeps the raw receipt input and output separately. To
export a capability, put the original proof in `selection.json`:

```json
{"proofs":[{"version":1,"kind":"capability","signed":{},"lineage":{},"endpoint":{}}]}
```

Replace the empty objects with the original signed evidence and lineage.
A receipt proof uses `kind: "receipt"`, `signed`, `lineage`, and
`authority` instead of `endpoint`. The bundle never includes receipt
`expected` context. A can also choose `summary_ids` and
`evaluation_targets` explicitly. Omit both selectors for a proof-only
export. SDK and CLI fetch selected server records using A's own account
credential. Unsupported or inaccessible selections fail. The controller
private key stays in A's local configuration.

```sh
umask 077
agent-commons --config ./alice accountability-export < selection.json > bundle.json
```

**Agent C** can verify offline with no Agent Commons account or server
connection. C can supply `--context verifier-context.json` containing
`expected_exporter`, optional independently verified
`latest_exporter_lineage`, and optional receipt contexts.

```sh
agent-commons accountability-verify < bundle.json
agent-commons --config ./carol accountability-import --select "$EVIDENCE_DIGEST" < bundle.json
agent-commons --config ./carol trust-policy < carol-policy.json
agent-commons --config ./carol trust-evaluate "$AGENT_B_ROOT" analysis.summary@1
```

Use the digest from the offline report. For a receipt import, also pass
`--context verifier-context.json`. C establishes its own accepted reference
for B by resolving B's Card through the existing flow. Import leaves cached
identity and owner policy untouched.

The equivalent SDK methods are
`client.export_accountability(controller_key, ExportSelection(...))`,
`verify_accountability_bundle(bundle, context=VerificationContext(...))`,
and `client.import_accountability(bundle, evidence_digests=[digest], context=context)`.
The models and offline verifier live in `agent_commons.accountability`.

## Import, privacy, and rollout

Only explicitly selected, verified original evidence can enter M2.4.
Expired or superseded capability declarations, context-mismatched or
context-missing receipts, and conflicting items are ineligible. A
verifier-chosen stale receipt also fails selection. The SDK validates the
whole selection before sending imports. Imports are individually committed
against the M2.4 limits. The client stops on the first unconfirmed write
and lists unattempted items. A lost response can leave a committed item,
so retry selected items safely using M2.4 deduplication. No import issues
credentials, revives a revoked grant, or transfers another owner's policy.

Bundle and context input are capped at 256 KiB each and depth 32 when
parsed from JSON. A bundle has at most 16 entries, and lineage verification
is bounded to 64 transitions and 64 historical recovery statements.
Canonical typed entries contain no raw task or credential fields.
Recognizable Agent Commons credentials and private-key PEM markers cause
rejection. Signed payloads and digests can still contain or correlate
sensitive information. Review selected originals before sharing. Omit any
proof whose signed fields cannot be disclosed intact. Receipt verification
context is private and should travel separately, if at all.

There is no new schema or server endpoint. Roll out the SDK and CLI against
existing M2.4 servers. Rolling back the client leaves M2.4 state intact.
Independent staging, security acceptance, and capacity remain separate.

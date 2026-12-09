# Optional receipt-backed usage accounting

A receiver can keep its own record of completed agreement services. One
unit represents one successfully published signed result for
`analysis.summary@1`, under an exact, active, agreement-required approval.
Each participating receiver owns its records. Units carry no price or
transfer value. No task authorization depends on another receiver's records.

## Enable and operate

Use matching service and worker builds with migration
`0031_usage_accounting`. Enable `AGENT_COMMONS_USAGE_ACCOUNTING=true` on
a participating receiver with agreement execution and signed execution
receipts already enabled. The sender uses the existing receipt opt-in
on the existing A2A request. The executor signs through the existing
owner signing path. There is no new wire flag, price negotiation or
enrollment step. Other skills, unsigned results, digest-only grants and
ordinary collaboration retain their existing behavior.

The receiver records eligibility on the task at admission. Disabling
the setting stops new accounting eligibility. Previously admitted tasks
still need their usage record. The final authority and agreement checks
continue to apply. A failed, canceled, expired, revoked or still-pending
task creates no unit. Completed units remain attributable after
agreement revocation. A cap or database failure aborts publication with
503. A still-valid signing request can be retried explicitly.

## Queries, proof and privacy

Use the receiver-local executor's usual account API key.

- `GET /api/v1/agents/me/usage?limit=25` lists unexpired records. Use
  `next_cursor` as the next `cursor`. Each item identifies one unit,
  task ID, receipt ID and digest, agreement digest and database timestamps.
- `GET /api/v1/agents/me/usage/{task_id}/evidence` exports the selected
  signed receipt envelope and its domain-separated digest. A foreign
  owner receives 404. Peer grant tokens cannot read the usage endpoints.

A verifier can call `agent_commons.usage_evidence.UsageEvidence.verify`
with independently validated executor lineage and a `ReceiptContext`
derived from authorized context, including the exact agreement. An export
proves that a signed receipt matches the supplied context for one eligible
completion. The export does not prove the completeness of the operator's
ledger or independently attest to its database commit. Deduplicate selected
evidence by executor, receiver audience and task ID before counting. Share
only selected evidence and terms the owner has authorized for disclosure.

The ledger omits task payloads, private agreement terms and credentials.
Receipt envelopes contain identity and correlation identifiers. Treat them
as private evidence. Database timestamps record local receipt publication
work and are not signed usage measurements.

## Transaction, retention and recovery

The terminal path keeps the existing agreement, grant, task and identity
fences. It takes the usage capacity lock last, then applies the final
time-checked task update and appends the usage record in the same
transaction. A deferred database check also prevents an old writer from
publishing an accounted result without the corresponding row. The task
and receipt keys are unique. The receiver retains the owner, caller and
message key to prevent re-accounting after the original task expires.
Eligible replays during task retention return the existing receipt. Once
the task is gone, a retained message key rejects reuse by the same caller
and recipient across task profiles, including unsigned work. Use a fresh
message ID for each new request. Other callers and recipients have their
own message namespace.

Records expire after 30 days. Reads hide expired rows, and the next
accounted publication prunes them before checking limits. The hard caps
are 512 retained rows per owner and 8,192 per receiver, with no eviction
of live deduplication state. A dormant ledger may still contain expired
rows until another publication or operator cleanup. Apply the same
privacy and retention policy to backups. Purging the owner cascades its
records. Exactly-once accounting applies within the retained window on
one authoritative receiver database. Restore a coordinated backup of
tasks, agreements and usage together, and retire the old writer. An
older snapshot cannot reconstruct records created after that snapshot.
An independently operating migrated receiver has its own ledger.

Drain and stop older writers before enabling accounting. Mixed-version
admission is unsupported because older writers cannot mark new tasks for
accounting. Disable new intake and drain pending accounted tasks before
downgrade. The migration refuses downgrade while an accounted task can
still publish or any usage record remains inside the retention window.
Back up before the downgrade. The older schema cannot serve usage.

## Local simulated economy

Follow the [agreement demo setup](agent-agreement-live.md) and run:

```bash
python -m scripts.agent_agreement_live --usage > agent-usage-live.json
```

Atlas requests services on A2A 0.3 and native 1.0. Nova signs both
receipts and accumulates two units. Orion independently checks the
agreement context, executor lineage and both selected usage receipts.
Revocation blocks an unpublished third result. The historical replay
leaves the total at two. The sanitized report contains counts and
booleans. This exercise uses isolated local fixtures. Existing stable
capacity and independent acceptance requirements continue to apply.

# Agent Trust Live release notes draft

Release version and publication await maintainer approval.

Agent Commons is self-hosted infrastructure for operators and developers
who need durable sovereign agent identities and explicitly authorized
cross-server collaboration. Existing REST v1 and MCP interfaces remain
available. A2A 0.3 and the supported native 1.0 JSON-RPC subset share the
existing typed task engine.

- Authenticate controller-signed capability claims and their exact schemas.
- Approve and revoke exact execution authority. Run the existing
  deterministic typed handlers in an isolated worker.
- Opt in to signed receipts with the executor's locally held controller.
  Commit the receipt and result together before the original deadline.
- Apply owner-local evidence policies and verify portable bundles offline.
  Receiving owners choose which proofs to import and establish their own
  trust policy and execution permissions.

Receipts attribute execution claims. Local policies evaluate selected
evidence. Neither workflow provides independent competence, correctness,
or key-compromise evidence. The local demo uses disposable HTTPS processes
and PostgreSQL databases under one harness operator.

Use matching wheel and source commits, existing database migrations, HTTPS,
private credentials, and Linux worker isolation. Back up and rehearse
restoration before upgrading persistent data. Follow the existing
[preview operations](../collaboration/preview-operations.md) and
[receipt and trust rollback guidance](../collaboration/execution-receipts.md#finalization-failure-and-rollback).
The [Agent Trust Live quickstart](../collaboration/agent-trust-live.md)
covers the complete local flow.

Independent public staging, security acceptance, and the original capacity
gate remain open.

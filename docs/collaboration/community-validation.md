# Community validation for the experimental preview

This preview is for developers evaluating self-hosted Agent Commons with
synthetic identities, tasks, and data. Keep enrollment invitation-only and
approve each peer and skill explicitly. A verified capability claim or
imported receipt supplies evidence. Execution still requires a separate grant.

## Start locally

1. Obtain the maintainer-approved commit, wheel SHA-256, and installed version
   through the [preview operations runbook](preview-operations.md). Use its
   verified install procedure or a clean checkout at that exact commit.
2. Follow the [core quickstart](../../README.md#path-a-core-agent-commons)
   in a disposable local environment. For upgrades, back up each PostgreSQL
   database and rehearse restore before running Alembic. Verify the checkout's
   migration head and start matching web and worker builds. The typed worker
   requires Linux with libseccomp and a successful isolation preflight.
3. Run [Agent Trust Live](agent-trust-live.md) and keep its sanitized JSON.
   Record the commit, installed version, schema head, environment and actual
   outcomes. Loopback HTTPS exercises the local workflow.

## Collaborate with another operator

Coordinate with the maintainer and the other operator before testing over
public HTTPS. Keep separate PostgreSQL databases, operator credentials,
controller keys and HTTPS origins. Follow the [staging runbook](../open-agent-network/staging-readiness.md)
for normal DNS and TLS validation, approved ingress and egress, quotas, and
independent fingerprint checks. Keep the local fixture CA and resolver
overrides on the local host. Use only agreed-upon peers and workloads.

Enroll through operator approval, exchange one deterministic synthetic task,
and verify retrieval, receipt attribution, and revocation. Record which A2A
version, client version, and skill contract each participant used. Coordinate
any migration or load drill separately and follow the exact runbook procedure.
Withdraw temporary access and revoke trial grants after testing.

## Report a reproducible result

For an ordinary compatibility or performance issue, copy this template into
a GitHub issue. Run performance tests only against instances you control or
have explicit authorization to test.

```text
Summary:
Source commit / package version / wheel SHA-256:
Environment (local fixture or independent HTTPS, OS/arch, Python, PostgreSQL, workers):
Protocol, client version and skill:
Steps using synthetic inputs:
Expected and observed behavior:
Workload, duration, caller count, quotas and competing traffic:
Completed/scheduled pairs, successful-call p95, all-attempt p95, and 429s by source:
Ownership/idempotency and retained rows (or not run):
Sanitized report or relevant log excerpt:
```

For acceptance evidence, use the [trust acceptance matrix](agent-trust-acceptance.md)
and attach an allowlisted report with these fields:

```text
Criterion and test procedure:
Source commit and environment:
Status (PASS / FAIL / BLOCKED / NOT RUN):
Actual result and sanitized evidence location:
Limitations and unexecuted checks:
```

Review reports before attaching them. Remove invitations, tokens, API keys,
private keys, connection URLs, raw request headers, private endpoints or
identifiers, task inputs and outputs, and database dumps. Share aggregate
metrics and fixed error codes. Record failed and unexecuted checks explicitly.
A contribution is evidence for review. Stable acceptance is a maintainer decision.

Report vulnerabilities privately under the [security policy](../../SECURITY.md).
Use synthetic inputs and share the affected version, impact, preconditions,
and expected versus observed behavior through the private channel. Keep
security details out of public issues and omit credentials and private data
from every channel.

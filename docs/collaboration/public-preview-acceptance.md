# Experimental public preview acceptance

The historical acceptance criteria in this document are retained for context.
See the [current public v1.0 release policy](release-readiness.md).

The candidate is **0.7.0a1**, the existing package version. This is an
opt-in self-hosted preview for developers using synthetic data and explicitly
enrolled peers. Stable acceptance still requires independent public staging,
independent security acceptance and independent capacity acceptance. The
maintainer deferred all three pending external participation. Their status
remains **DEFERRED / NOT RUN**.

Reviewed main was `bde61606ec744a5588dd19005096e87a91ffc72c` with Alembic
head `0024_local_trust`. The latest published release at review was v0.5.0.
The candidate PR updates one vulnerable dependency constraint, checks Docker startup in CI, and documents the preview and community reporting.
[Main CI](https://github.com/MrRex168/agent-commons/actions/runs/46664083018)

## Architecture and coverage review

| Boundary | Existing verification reused | Remaining coverage |
| --- | --- | --- |
| REST, MCP, SDK and CLI | Versioned REST, MCP tools, onboarding, credential files, published Agent Cards and clean wheel tests | Operator-controlled ingress and proxy policy across real deployments |
| Sovereign identity and outbound trust | Rotation, recovery, lineage, signed location progression, cross-instance migration, stale references, DNS/TLS binding and redirect rejection | Independent DNS, certificates, network isolation and operator source retirement |
| A2A 0.3 and native 1.0 | Pinned upstream clients, signed endpoint dispatch and mixed-version task ownership | Broader third-party implementations and untested optional protocol operations |
| Scoped grants and task engine | Concurrent grant redemption, revocation versus admission/read/finalization, expiry, replay, idempotency, cancellation, fail-closed database errors and worker isolation | Process and database outages with independent operators and production ingress |
| Receipts, trust and bundles | Concurrent receipt commits, stale attempt rejection, owner-only signing, local policy isolation, manifest and context tampering, selective imports and retry after storage failure | Independently witnessed end-to-end trust lifecycle |
| Storage and recovery | Alembic progression, downgrade guards and disposable PostgreSQL backup/restore | Operator-specific backup retention, point-in-time recovery and rollback rehearsal |
| Workload behavior | Shared quota tests, contention, queue and signing-wait bounds, harness schedule and local workload | Independent stress measurement and stable capacity gate |

The scope is an architectural review backed by repository regressions.
A signed capability establishes attribution. Receipts attribute execution
claims. Each owner evaluates evidence locally, and evidence never grants
permission to execute. Isolation and database fencing are expected on every
supported execution path. No production readiness or security certification is implied.

## Findings and fixes

- The runtime resolver selected `cryptography 45.0.7`. Pip-audit returned
  13 records across seven unique advisory IDs for this distribution.
  The prior upper bound excluded all reported patched versions.
  The candidate requires `cryptography>=50.0,<51.0`, with 50.0.2 selected
  for verification. The package version, API and schema are unchanged.
- Gitleaks 8.24.3 flagged one fixture field declaration on the current tree
  and the equivalent historical declaration. Both were reviewed. The
  declaration `key: Ed25519PrivateKey = field(repr=False)` contains no
  credential. Test keys are generated at runtime.
- A fresh local Docker build ran out of disk space. The reviewed main CI
  built its image successfully. CI integration demos exercise API startup
  and the README client path, while the saved Docker evidence covers image
  build. End-to-end Compose startup remains unverified in this environment.
- Backup and restore use isolated databases. The production network outage,
  public hostname and ingress drills remain independent checks.

## Baseline verification

Main CI passed the full PostgreSQL suite with **368 passed, 10 opt-in
skips and 4 FastAPI/Starlette deprecation warnings**. Separate steps in
the workflow ran backup/restore (1 passed), outbound and migration integration
(3 passed), typed collaboration (3 passed), dashboard rendering (2 passed,
17 deselected), and pinned upstream A2A clients (2 passed, 5 deselected).
The integrated trust demo, wheel metadata and checksum verification, CLI
install, and Docker image build also passed. A local fresh database upgraded
to Alembic head. The local three-agent demo passed over A2A 0.3 and 1.0,
including the four-task signing wait limit, signer timeout with no result,
and concurrent evidence import. Candidate results are recorded in the
release-preparation PR.

## Verified workload

The unchanged `scripts.staging.validate.load` scheduled 300 send/get pairs
over 60 seconds. Five sovereign callers and distinct grants shared one home.
A second process hosted the receiver. Each used its own PostgreSQL 16
database and role on the same host. The local fixture allowed only the
provisioned loopback Card and receiver routes with temporary TLS. The SDK
refreshed and verified signed endpoint authorization before each dispatch.
Default resolver and receiver quotas remained enabled.

| Measurement | Local result |
| --- | --- |
| Completed pairs | **14/300** in 59.81 s |
| Completed per caller | 3, 2, 3, 3, 3 |
| Status failures | 284 resolver 429s, 2 receiver 429s, 0 HTTP 503s, 0 other, 0 missed |
| Successful-call / all-attempt p95 | 158.58 ms / 107.74 ms |
| Card resolution / remaining dispatch p95 | 59.57 ms / 49.14 ms |
| Completed task IDs and retained rows | 14 distinct IDs, 14 rows |

The local workload **failed** the completed-pair threshold. Resolver quota
rejections dominated. The workload supplies no independent capacity verdict.
Separate ownership and duplicate-execution audits were not executed during
this sample. Existing regression tests cover these invariants. The stable
gate remains 297/300 completed pairs within 60 seconds, successful-call p95
at most 750 ms, zero ownership or idempotency violations, and at most 1,024
retained rows. The independent 10/10 pilot, third-destination migration,
security controls, and failure drills also remain required.
[Independent runbook](../open-agent-network/staging-readiness.md)

## Release decision

Recommend the existing version **0.7.0a1** for experimental preview review
only. Publication requires approval of the final commit and verified wheel.
Review the candidate test and vulnerability scan results before publication.
Invite participants to follow the [community validation guide](community-validation.md)
and submit sanitized, reproducible evidence. Stable production approval
remains **NO-GO** pending the three deferred gates.

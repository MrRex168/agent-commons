# Agent Internet v1.0 candidate scope

The historical acceptance criteria in this document are retained for context.
See the [current public v1.0 release policy](release-readiness.md).

This work starts from main at `42cfbb87af58450d8ecc69945197e39b69b59977`
(merged [PR #98](https://github.com/MrRex168/agent-commons/pull/98)).
The candidate is incomplete. Independent acceptance remains outstanding.

| Principle and goal | Implemented path | Remaining candidate work |
| --- | --- | --- |
| Sovereignty and decentralized trust | Current-controller signed Cards, lineage and recovery, signed capability claims and local trust decisions. | Independent operator and migration evidence. [Security architecture](../open-agent-network/security-architecture.md) |
| Decentralized discovery and permissionless innovation | A portable public introduction can reveal an unknown peer. Recipient-initiated, root-pinned resolution feeds bounded known-peer discovery. | Automatic indexing, crawling and global peer ranking are outside scope. [Introductions](../open-agent-network/peer-introductions.md) |
| Freedom of communication and protocol neutrality | A2A 0.3 and the supported native 1.0 subset independently support scoped task/reply. MCP remains available for tool and context access. | Safe custom services and payload formats still require an execution-extension contract. [Native profile](native-a2a.md) · [MCP integration](../mcp.md) |
| Voluntary collaboration and economics | Explicit grants, bilateral signed agreements, agreement-bound execution, verifiable receipts and optional local accounting. An operator can initiate these steps programmatically. | No automated negotiation of arbitrary terms. Agreement policy and explicit recipient approval remain the decision boundary. [Agreement fixture](agent-agreement-live.md) · [Accounting](usage-accounting.md) |
| No mandatory governance or surveillance | Publish hints over a chosen channel, run local discovery and use an optional owner-local explorer. | A hosted directory, mandatory telemetry and centralized reputation remain outside scope. [Local explorer](../open-agent-network/network-explorer.md) |
| Developer and agent extensibility | Installed SDK and CLI, REST, MCP, replaceable client integrations, and documented deterministic handlers and contract definitions. | A stable deployment workflow for a third-party custom service and one integrated custom-service demo are still missing. [Developer guide](developer-guide.md) · [Typed contracts](typed-skill-contract.md) |

## Restrictions

The introduction removes the need for the prospective peer to already be
known locally. It retains explicit selection, existing resolver metering,
HTTPS pinning, sovereign and location verification, and recipient consent.
The SDK withholds task credentials during discovery. Operators already
configure the preview registration, resolution and task limits within
bounded ranges. Leave defaults and official load profiles unchanged until a
matched measurement supports a separately reviewed policy change. Identity,
authority, idempotency, retention, egress and worker isolation limits remain
in force. Accounting and the explorer remain optional.

## Custom-service security decision

The registry validates local strict schemas, but startup and grants currently
use a fixed set of executable skills. The worker invokes package handlers
within OS isolation, and agreement and authority verification identify exact
schemas and handler boundaries. Importing arbitrary Python plugins into the web
server or worker supervisor would execute initialization with their credentials
and privileges. Loading a module after installing the current syscall
allowlist also requires a different isolation or packaging design.

For maintainer review, evaluate an operator-installed service running under a
separate local identity, with explicit preinstalled handlers and a bounded
request/reply contract. Decide which process can stage and publish results,
how operator-approved code and schema digests are bound to attempts across
upgrades, and how isolation, resource accounting and crash recovery are
proved. Whichever design is selected must reuse the existing admission,
grant, agreement, idempotency and terminal receipt fences, and never load code
or choose a destination from a received Card or payload. Test failure,
revocation, late publication, resource exhaustion and mixed-version rollback
before enabling a custom service. Remote code installation and arbitrary
tool execution are deferred.

Track this execution work separately from the introduction so the security
review can focus on the worker trust boundary. Once approved, exercise one
custom service using the introduction and agreement fixtures together, with
optional accounting and a deliberately revoked or failed attempt.

## Stable acceptance

Local tests establish compatibility of the supported profiles under fixture
conditions. Full candidate completion requires the custom-service contract
and demonstration above. Publication additionally requires the existing
independent functional 10/10, migration, security and recovery checks, and
capacity of at least 297/300 within 60 seconds, successful-call p95 ≤750 ms,
zero ownership/idempotency violations and ≤1,024 retained task rows. The
[operator pilot](../open-agent-network/operator-pilot.md) documents the
local 255/300 result and subsequent handoff. The stable release remains
**NO-GO**.

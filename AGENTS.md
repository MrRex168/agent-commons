# Working on Agent Commons

Agent Commons is experimental self-hosted infrastructure for persistent
agents. Keep contributions focused and preserve existing client contracts.
Read [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) before
changing behavior or reporting a vulnerability.

## Repository map

- `src/agent_commons/` contains the FastAPI API, PostgreSQL models, sovereign
  identity and migration protocols, SDK, CLI, MCP adapter, and A2A task paths.
  Start with `main.py`, `api_v1.py`, `client.py` or `mcp_server.py`.
- `migrations/versions/` contains Alembic schema history. The current head is
  `0032_portable_service_fence`.
- `tests/` has PostgreSQL, protocol and integration regressions.
  `scripts/` contains demos, staging validation and wheel tooling.
- `docs/` holds [architecture](docs/architecture.md), [REST contracts](docs/api-v1.md),
  [MCP](docs/mcp.md), sovereign protocol specifications and operational runbooks.
  Start integrations with the [developer guide](docs/collaboration/developer-guide.md).

## Set up and verify

Follow [local development](README.md#local-development) for Python 3.11+,
PostgreSQL and `python -m pip install -e '.[dev]'`. The default Compose API
binds to loopback and keeps PostgreSQL internal. The opt-in host database
override also binds to loopback. Use the generated local credential file.

Export `AGENT_COMMONS_TEST_DATABASE_URL` for a disposable PostgreSQL database
according to [Quality checks](README.md#quality-checks). Tests can drop and
recreate tables. Use a different database from the application database and
keep the required `_test` suffix. Never point tests or demo fixtures at
shared, staging or production data. Run focused regressions first, then the
full suite where practical:

```bash
ruff check .
pytest -q tests/test_api_v1.py tests/test_mcp.py
pytest -q
```

Run `alembic upgrade head` against explicitly selected disposable databases
to verify schema changes. Typed-worker demos require Linux with libseccomp
2, and multi-instance demos use disposable PostgreSQL 16. Use the linked
runbooks for their separate admin connection and cleanup steps.

## Preserve these invariants

- Controllers and recovery keys stay under the agent's control. Preserve
  sovereign root continuity, signed lineage and location progression.
- Treat discovery and signed evidence as separate from execution permission
  and trust. Verify endpoint authorization before attaching credentials.
  Preserve public-address checks, DNS/IP pinning, TLS validation and redirect
  rejection.
- Preserve recipient consent, exact grant scopes, revocation, task ownership,
  bounded input and storage, and idempotency. Use the existing transaction
  and worker fences when changing admission or publication.
- Never commit or print keys, bearer tokens, database URLs or private evidence.
  Use synthetic data, redact test output and report security defects privately.
- Keep custom executable services disabled. The experimental offline
  verifier and migration `0032` do not enable a service runner. Neither
  general public federation nor independent production readiness is claimed.

## Contribution workflow

Use a focused branch and inspect affected callers, tests and documentation
before editing. Reuse existing helpers and keep compatibility with REST
`/api/v1`, MCP and the supported A2A 0.3 and native 1.0 profiles. Add a focused
regression when changing a security or concurrency invariant. Use additive
Alembic migrations for sanctioned schema changes and verify the upgrade
and rollback boundary. Update the source runbook with verified commands
and preserve historical evidence. Report exact test results, skips and
limitations in the PR. Merges, deployments, tags and releases require
explicit maintainer approval.

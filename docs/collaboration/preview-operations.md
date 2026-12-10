# Preview distribution, upgrade, and recovery

## Build for maintainer review

Select the exact approved commit after merge and record its full SHA and
the package version in its `pyproject.toml`. Independent staging can use a
verified wheel built from that commit before any tag or release exists.
Use PR-head and CI test-merge artifacts for review unless the artifact's
source SHA is the exact approved deployment commit. Publication is a
separate maintainer decision.

Use Python 3.11+ with pip, Git, and tar. From the repository checkout, build
in an isolated environment using the pinned backend. Use an empty output path.

```bash
python -m venv /tmp/ac-preview-build
/tmp/ac-preview-build/bin/python -m pip install 'hatchling==1.29.0'
/tmp/ac-preview-build/bin/python scripts/build_preview_wheel.py \
  --commit "$APPROVED_COMMIT" --output /tmp/ac-preview-artifacts
```

The builder archives tracked source at that SHA, uses its commit timestamp
as `SOURCE_DATE_EPOCH`, and checks the wheel metadata, package modules and
entry points. Preserve the recorded toolchain when comparing reproducible
builds. The output consists of a versioned wheel, `SHA256SUMS`, and
`release-build.json`. The manifest records the wheel filename, SHA-256,
source commit, and version. Its `proposed_tag` is publication metadata. CI stores these three
files as review artifacts. Only the maintainer publishes selected assets.
Database dumps, environments, fixture reports, and configuration secrets
are outside the release asset set.

## Verify the exact wheel

Obtain the wheel, checksums, and manifest from the approved build or this
repository's approved GitHub release assets, if available. Obtain the full
`APPROVED_COMMIT`, `APPROVED_VERSION`, and `APPROVED_SHA256` through a
trusted maintainer channel. Check the manifest and wheel against those
values before installing. A checksum confirms byte integrity. It does not
authenticate the publisher.

```bash
(
set -eu
cd /tmp/ac-preview-artifacts
wheel="agent_commons-${APPROVED_VERSION}-py3-none-any.whl"
python - "$APPROVED_COMMIT" "$APPROVED_VERSION" "$APPROVED_SHA256" "$wheel" <<'PYTHON'
import hashlib
import json
import sys
from pathlib import Path

commit, version, digest, wheel = sys.argv[1:]
manifest = json.loads(Path("release-build.json").read_text())
expected = {"source_commit": commit, "version": version, "sha256": digest, "wheel": wheel}
if any(manifest.get(key) != value for key, value in expected.items()):
    sys.exit("Wheel manifest does not match the approved build")
if hashlib.sha256(Path(wheel).read_bytes()).hexdigest() != digest:
    sys.exit("Wheel SHA-256 does not match the approved build")
PYTHON
python -m venv /tmp/ac-preview-install
/tmp/ac-preview-install/bin/python -m pip install "./$wheel"
test "$(/tmp/ac-preview-install/bin/agent-commons --version)" = "$APPROVED_VERSION"
/tmp/ac-preview-install/bin/python -c 'import sys; from importlib.metadata import version; from agent_commons.main import app; from agent_commons.client import CommonsClient; assert app.version == version("agent-commons") == sys.argv[1]; assert callable(CommonsClient.delegate)' "$APPROVED_VERSION"
)
```

Use a fresh environment and the explicit wheel path. Python dependencies
resolve separately. Never install the unrelated PyPI project by name.
The wheel includes the application, SDK, worker, and CLI. Run Alembic from
the matching source checkout, which also contains demo and dashboard scripts.

## Upgrade or take a cold backup

1. Record the database revision, artifact checksum, canonical HTTPS audience,
   per-recipient skill assignments, and storage retention settings. Protect
   database credentials, controller and recovery keys, TLS material, static
   peer config, and client-side API and bearer secrets separately. A database
   dump preserves token hashes and approvals. It cannot restore a lost bearer
   or private signing key. Credentials still expire normally after a restore.
2. Block ingress that can submit tasks or change state. Leave workers running
   until the read-only query
   `SELECT count(*) FROM a2a_tasks WHERE state IN ('submitted','working');`
   returns zero on a preview database. On v0.5 at revision `0014_a2a_tasks`,
   tasks are synchronous. Wait for in-flight HTTP operations to finish. If
   active preview work cannot drain, stand down and investigate. No forced
   interruption or automatic task resubmission is part of this procedure.
3. Stop workers and all old web writers. Create a private PostgreSQL custom
   dump for each database with PostgreSQL tools compatible with the server.
   Use a protected connection service or password file and a mode-0700 backup
   directory. Examples assume libpq connection settings injected privately.

   ```bash
   umask 077
   pg_dump --format=custom --file=agent-commons.dump
   pg_restore --list agent-commons.dump >/dev/null
   ```

4. Rehearse restoration into a new, empty, isolated PostgreSQL 16 database.
   Provision the intended role, ownership and privileges. Preserve ownership
   and ACLs if the original roles exist. The commands below omit ownership and
   ACL restoration for an isolated target with independently provisioned local
   roles. Apply and verify the intended production grants separately before use.

   ```bash
   pg_restore --exit-on-error --single-transaction --no-owner --no-acl \
     --dbname "$EMPTY_RESTORE_DATABASE" agent-commons.dump
   alembic current
   alembic upgrade head
   alembic current
   ```

   Run Alembic with `AGENT_COMMONS_DATABASE_URL` pointing to the verified
   restore target. A v0.5 upgrade starts at `0014_a2a_tasks` and runs
   through the approved checkout's head, currently `0032_portable_service_fence`. See the
   [RC1-A migration and rollback notes](portable-service-identity.md#migration-and-rollback).
   Retain pre-upgrade backups. Downgrade deletes preview history, typed
   tasks, typed grants and approvals across the respective boundaries.
   Review the later authority, receipt, and local trust guards before rollback. A return to v0.5 with preserved pre-upgrade
   state requires restoring its backup using the old build. Later writes
   require separate recovery decisions.
   [Downgrade matrix](release-readiness.md#upgrade-and-rollback)

5. Start web and worker from the same verified wheel with the intended
   audience, database connection and skill policy. The worker preflights
   seccomp at startup and refuses operation if isolation is unavailable.
   Confirm health, identity and follows, legacy and typed task retrieval,
   owner history, and an authorized synthetic task before reopening ingress.
   If an endpoint or controller changes, review signed location progression
   and re-enroll as required. Never assume a dump authorizes a new endpoint.

## Reproduce the disposable rehearsal

With PostgreSQL 16, `pg_dump`, `pg_restore`, Python development dependencies
and Linux seccomp, set `AGENT_COMMONS_DEMO_DATABASE_URL` to a disposable local
admin URL and `AGENT_COMMONS_TEST_DATABASE_URL` to a distinct disposable test
database. Run:

```bash
AGENT_COMMONS_PREVIEW_RESTORE=1 pytest -q tests/test_preview_restore.py
```

The fixture starts on the published v0.5 migration schema and seeds its
legacy task layout. It restores a pre-upgrade backup separately and verifies
that the restored v0.5 schema upgrades and serves the original legacy task.
It upgrades the source databases, enrolls a typed grant, drains a submitted
task through the bounded worker, and restores two backups into separate
databases and role configurations. It checks original credentials, active
grant, signed identities, follow, tasks, history and fresh legacy and typed
work after recovery. The ephemeral origins are preserved for the rehearsal.
Production credentials and databases are outside the test.

"""Rehearse the v0.5 schema upgrade and a cold restore with real peer operations."""

import hashlib
import os
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from agent_commons.a2a_tasks import _completed_task
from agent_commons.client import CommonsClient, _sign, public_multikey
from agent_commons.receipts import ReceiptPayload, SignedExecutionReceipt
from agent_commons.usage_evidence import usage_receipt_digest
from scripts.agent_collaboration_live import (
    approve_and_enroll,
    finish,
    local_dispatch,
    task_arguments,
)
from scripts.agent_internet_live import (
    AGENTS,
    FOLLOWS,
    card_path,
    follow,
    grant,
    publish,
    register,
    request,
    resolve,
    rpc,
    send_message,
)
from scripts.agent_internet_live_support import Server, _driver_url, isolated_databases, make_tls
from scripts.collaboration_live_evidence import SUMMARY


def backup_tool(database, *command, source=None, destination=None):
    # Pass the disposable role credentials in the child environment, outside argv and logs.
    subprocess.run(
        command,
        env={
            "PATH": os.environ["PATH"],
            "PGHOST": database.host,
            "PGPORT": str(database.port or 5432),
            "PGUSER": database.username,
            "PGPASSWORD": database.password,
            "PGDATABASE": database.database,
        },
        stdin=source,
        stdout=destination if destination is not None else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=30,
    )


def restore_database(source, destination, dump):
    try:
        with dump.open("xb") as archive:
            backup_tool(
                source,
                "pg_dump",
                "--format=custom",
                "--no-owner",
                "--no-acl",
                destination=archive,
            )
        with dump.open("rb") as archive:
            backup_tool(
                destination,
                "pg_restore",
                "--dbname",
                destination.database,
                "--exit-on-error",
                "--single-transaction",
                "--no-owner",
                "--no-acl",
                source=archive,
            )
    finally:
        dump.unlink(missing_ok=True)


def seed_v05_task(node, caller, recipient, result):
    with psycopg.connect(_driver_url(node.database)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0014_a2a_tasks",
        )
        db.execute(
            "INSERT INTO a2a_tasks "
            "(id, caller_root, recipient_agent_id, message_id, request_digest, result, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, now() + interval '1 day')",
            (
                result["id"],
                caller.root,
                recipient.agent_id,
                uuid4().hex,
                hashlib.sha256(b"test message").hexdigest(),
                Jsonb(result),
            ),
        )


def get_task(client, node, token, identifier):
    return request(
        client,
        "POST",
        node,
        "/a2a",
        token=token,
        body=rpc("tasks/get", {"id": str(identifier)}),
    )["result"]


def assert_drained(node):
    with psycopg.connect(_driver_url(node.database)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0032_portable_service_fence",
        )
        assert db.execute(
            "SELECT count(*) FROM a2a_tasks WHERE state IN ('submitted', 'working')"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT convalidated FROM pg_constraint WHERE conname = 'ck_task_portable_disabled'"
        ).fetchone() == (True,)


def rehearse_status_cutover(node, grant_id):
    def downgrade():
        subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "0029_exact_refresh_counters"],
            env=node.environment(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )

    with psycopg.connect(_driver_url(node.database), autocommit=True) as db:
        exact = "SELECT timestamps FROM grant_status_counters WHERE grant_id = %s"
        args = (grant_id,)
        legacy_bucket = "grant-status-grant:0"
        legacy_insert = "INSERT INTO preview_quotas VALUES (%s, ARRAY[clock_timestamp()])"
        head = "SELECT version_num FROM alembic_version"
        # Restored quota state belongs to the same original grant.
        assert len(db.execute(exact, args).fetchone()[0]) == 1
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(legacy_insert, (legacy_bucket,))
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(
                "UPDATE grant_status_counters SET timestamps = "
                "array_fill(clock_timestamp(), ARRAY[5]) WHERE grant_id = %s",
                args,
            )

        db.execute(
            "UPDATE grant_status_counters SET timestamps = "
            "ARRAY[clock_timestamp() + interval '1 minute'] WHERE grant_id = %s",
            args,
        )
        with pytest.raises(subprocess.CalledProcessError):
            downgrade()
        assert db.execute(head).fetchone() == ("0030_exact_status_counters",)
        assert len(db.execute(exact, args).fetchone()[0]) == 1

        db.execute(
            "UPDATE grant_status_counters SET timestamps = "
            "ARRAY[clock_timestamp() - interval '2 seconds'] WHERE grant_id = %s",
            args,
        )
        downgrade()
        assert db.execute(head).fetchone() == ("0029_exact_refresh_counters",)
        with pytest.raises(psycopg.errors.UndefinedTable):
            db.execute(exact, args)

        db.execute(legacy_insert, (legacy_bucket,))
        db.execute(
            "UPDATE preview_quotas SET timestamps = "
            "ARRAY[clock_timestamp() + interval '1 minute'] WHERE bucket = %s",
            (legacy_bucket,),
        )
        db.execute(legacy_insert, ("grant-status-ingress",))
        db.execute(legacy_insert, ("grant-status",))
        shared = (
            "SELECT * FROM preview_quotas "
            "WHERE bucket NOT LIKE 'grant-status-grant:%' ORDER BY bucket"
        )
        previous_shared = db.execute(shared).fetchall()
        with pytest.raises(subprocess.CalledProcessError):
            node.upgrade("0030_exact_status_counters")
        assert db.execute(head).fetchone() == ("0029_exact_refresh_counters",)
        assert db.execute(
            "SELECT cardinality(timestamps) FROM preview_quotas WHERE bucket = %s",
            (legacy_bucket,),
        ).fetchone() == (1,)

        db.execute(
            "UPDATE preview_quotas SET timestamps = "
            "ARRAY[clock_timestamp() - interval '2 seconds'] WHERE bucket = %s",
            (legacy_bucket,),
        )
        node.upgrade("0030_exact_status_counters")
        assert db.execute(head).fetchone() == ("0030_exact_status_counters",)
        assert db.execute(shared).fetchall() == previous_shared
        assert db.execute(
            "SELECT count(*) FROM preview_quotas WHERE bucket = %s", (legacy_bucket,)
        ).fetchone() == (0,)
        assert db.execute("SELECT 1 FROM peer_grants WHERE id = %s", args).fetchone() == (1,)
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(legacy_insert, (legacy_bucket,))


def seed_usage(node, caller, executor, grant_id):
    # A stored signed envelope for an already purged task exercises recovery
    # without requiring the historical task or current agreement head at read time.
    now = datetime.now(UTC)
    digest = "1" * 64
    receipt = ReceiptPayload(
        version=1,
        receipt_id=uuid4(),
        task_id=uuid4(),
        attempt=uuid4(),
        message_id="backup-usage-fixture",
        caller_root=caller.root,
        executor_root=executor.root,
        controller=public_multikey(executor.key),
        identity_sequence=0,
        audience=node.url,
        skill=SUMMARY,
        input_schema_sha256=digest,
        output_schema_sha256=digest,
        authority_sha256=digest,
        grant_id=grant_id,
        agreement_sha256=digest,
        input_sha256=digest,
        output_sha256=digest,
        outcome="completed",
        started_at=now,
        prepared_at=now,
        deadline=now + timedelta(seconds=2),
    )
    signed = SignedExecutionReceipt(
        receipt=receipt, signature_multibase=_sign(executor.key, receipt.signing_payload())
    )
    with psycopg.connect(_driver_url(node.database)) as db:
        db.execute(
            "INSERT INTO usage_records "
            "(task_id, owner_id, caller_root, message_id, receipt_id, receipt_sha256, "
            "agreement_sha256, recorded_at, expires_at, signed_receipt) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now() + interval '30 days', %s)",
            (
                receipt.task_id,
                executor.agent_id,
                receipt.caller_root,
                receipt.message_id,
                receipt.receipt_id,
                usage_receipt_digest(signed),
                digest,
                Jsonb(signed.model_dump(mode="json")),
            ),
        )
    return signed


def rehearse_usage_cutover(node, signed, existing_task):
    def downgrade():
        subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "0030_exact_status_counters"],
            env=node.environment(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )

    with psycopg.connect(_driver_url(node.database), autocommit=True) as db:
        stored = "SELECT signed_receipt, receipt_sha256 FROM usage_records WHERE task_id = %s"
        args = (signed.receipt.task_id,)
        assert db.execute(stored, args).fetchone() == (
            signed.model_dump(mode="json"),
            usage_receipt_digest(signed),
        )
        # The migrated database must reject an otherwise-completed row with no unit.
        with pytest.raises(psycopg.errors.CheckViolation, match="requires its usage record"):
            db.execute("UPDATE a2a_tasks SET account_usage = true WHERE id = %s", (existing_task,))
        with pytest.raises(subprocess.CalledProcessError):
            downgrade()
        assert db.execute(stored, args).fetchone() is not None
        db.execute(
            "UPDATE usage_records SET expires_at = clock_timestamp() - interval '1 second'"
            " WHERE task_id = %s",
            args,
        )
        downgrade()
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0030_exact_status_counters",
        )
        with pytest.raises(psycopg.errors.UndefinedTable):
            db.execute(stored, args)


@pytest.mark.skipif(
    os.environ.get("AGENT_COMMONS_PREVIEW_RESTORE") != "1",
    reason="Requires disposable PostgreSQL and pg_dump/pg_restore on PATH",
)
def test_preview_backup_restore(tmp_path):
    admin_dsn = SecretStr(os.environ["AGENT_COMMONS_DEMO_DATABASE_URL"])
    cert, key, tls = make_tls(tmp_path)
    labels = ("atlas", "source")
    with (
        isolated_databases(admin_dsn.get_secret_value(), labels) as source,
        isolated_databases(admin_dsn.get_secret_value(), labels) as restored,
        isolated_databases(admin_dsn.get_secret_value(), ("atlas",)) as baseline,
        ExitStack() as resources,
        httpx.Client(verify=tls, trust_env=False, follow_redirects=False, timeout=10) as http,
    ):
        nodes = {
            name: Server.provision(resources, db, revision="0014_a2a_tasks")
            for name, db in source.items()
        }
        atlas_node, nova_node = (nodes[name] for name in labels)
        cards = [atlas_node.url + card_path("atlas"), nova_node.url + card_path("nova")]
        for node in nodes.values():
            node.start(http, cert, key, cards)
        atlas = register(http, atlas_node, "atlas")
        nova = register(http, nova_node, "nova")
        publish(http, atlas_node, atlas, 1)
        publish(http, nova_node, nova, 1)
        existing = resolve(http, atlas_node, atlas, nova_node, "nova")
        relationship = follow(http, atlas_node, atlas, existing)
        legacy = _completed_task(uuid4(), "test message", 12)
        seed_v05_task(atlas_node, nova, atlas, legacy)
        legacy_token, legacy_peer = grant(nova, atlas)
        skills = {nova.agent_id: [SUMMARY]}

        for node in nodes.values():
            node.stop()
        restore_database(atlas_node.database, baseline["atlas"], tmp_path / "baseline.dump")
        with psycopg.connect(_driver_url(baseline["atlas"])) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "0014_a2a_tasks",
            )
            assert db.execute("SELECT result FROM a2a_tasks").fetchone() == (legacy,)
            assert db.execute("SELECT count(*) FROM remote_agent_relationships").fetchone() == (1,)
        baseline_atlas = Server(atlas_node.listener, baseline["atlas"])
        baseline_atlas.upgrade()
        resources.callback(baseline_atlas.stop)
        baseline_atlas.start(http, cert, key, cards, peers=[legacy_peer])
        assert get_task(http, baseline_atlas, legacy_token, legacy["id"]) == legacy
        baseline_atlas.stop()

        for node in nodes.values():
            node.upgrade()
        atlas_node.start(http, cert, key, cards, peers=[legacy_peer])
        nova_node.start(http, cert, key, cards, collaboration=skills)
        assert get_task(http, atlas_node, legacy_token, legacy["id"]) == legacy

        with (
            local_dispatch(nodes, cert),
            CommonsClient(
                atlas_node.url,
                api_key=atlas.api_key,
                transport=httpx.HTTPTransport(verify=tls, trust_env=False),
            ) as sdk,
        ):
            peer = approve_and_enroll(
                http,
                sdk,
                atlas,
                nova,
                nova_node,
                existing,
                SUMMARY,
                atlas_node,
                skills,
            )
            submitted = sdk.delegate(**task_arguments(peer, SUMMARY, {"values": [2, 3, -1]}))
            assert submitted.status == "submitted"
            completed = finish(sdk, submitted, peer, nova_node, skills)
            history = sdk.list_collaboration_history()
            assert len(history.records) == 1 and history.records[0].artifact_digest
            identities = [
                request(http, "GET", node, f"{AGENTS}/me/identity/lineage", token=agent.api_key)
                for node, agent in ((atlas_node, atlas), (nova_node, nova))
            ]
            status_grant = peer.grant.grant_id
            usage_proof = seed_usage(nova_node, atlas, nova, status_grant)
            with psycopg.connect(_driver_url(nova_node.database)) as db:
                status_stamps = db.execute(
                    "INSERT INTO grant_status_counters (grant_id, timestamps) "
                    "VALUES (%s, ARRAY[clock_timestamp()]) RETURNING timestamps",
                    (status_grant,),
                ).fetchone()
            for name, node in nodes.items():
                # This fixture is the only writer. Finish the submitted work before shutdown.
                node.stop()
                assert_drained(node)
                restore_database(node.database, restored[name], tmp_path / f"{name}.dump")

            atlas_recovered, nova_recovered = (
                Server(nodes[name].listener, restored[name]) for name in labels
            )
            with psycopg.connect(_driver_url(nova_recovered.database)) as db:
                assert (
                    db.execute(
                        "SELECT timestamps FROM grant_status_counters WHERE grant_id = %s",
                        (status_grant,),
                    ).fetchone()
                    == status_stamps
                )
            rehearse_usage_cutover(nova_recovered, usage_proof, UUID(str(completed.id)))
            rehearse_status_cutover(nova_recovered, status_grant)
            for node in (atlas_recovered, nova_recovered):
                resources.callback(node.stop)
                node.upgrade()  # HEAD restores must also accept the normal startup check.
                assert_drained(node)
            atlas_recovered.start(http, cert, key, cards, peers=[legacy_peer])
            nova_recovered.start(http, cert, key, cards, collaboration=skills)
            assert [
                request(http, "GET", node, f"{AGENTS}/me/identity/lineage", token=agent.api_key)
                for node, agent in ((atlas_recovered, atlas), (nova_recovered, nova))
            ] == identities
            (followed,) = request(http, "GET", atlas_recovered, FOLLOWS, token=atlas.api_key)
            assert followed["id"] == relationship["id"]
            assert followed["remote_reference_id"] == existing["id"]
            assert followed["remote_root_fingerprint"] == nova.root
            assert get_task(http, atlas_recovered, legacy_token, legacy["id"]) == legacy
            assert sdk.list_collaboration_history() == history
            # Current task lookup exercises the original API key, grant, binding and result.
            assert sdk.get_task_status(completed.reference, grant=peer) == completed
            reply = request(
                http,
                "POST",
                atlas_recovered,
                "/a2a",
                token=legacy_token,
                body=send_message(uuid4().hex, "recovered"),
            )
            assert reply["result"]["status"]["state"] == "completed"
            queued = sdk.delegate(**task_arguments(peer, SUMMARY, {"values": [7]}))
            fresh = finish(sdk, queued, peer, nova_recovered, skills)
            assert fresh.artifact == {"count": 1, "minimum": 7, "maximum": 7, "total": 7}

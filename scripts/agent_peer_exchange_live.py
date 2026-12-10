"""Demonstrate reciprocal known-peer task/reply on isolated HTTPS servers."""

import argparse
import json
import os
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from agent_commons.client import CommonsClient, TypedTaskError
from agent_commons.peer_introduction import PeerIntroduction
from scripts.agent_collaboration_live import (
    approve_and_enroll,
    check_discovery,
    expect_error,
    finish,
    local_command,
    local_dispatch,
    task_arguments,
)
from scripts.agent_internet_live import REMOTE, card_path, follow, register, request, require, rpc
from scripts.agent_internet_live_support import Server, isolated_databases, make_tls
from scripts.collaboration_live_evidence import SUMMARY
from scripts.network_explorer_evidence import capture, migration_from_evidence, write_snapshot

LABELS = ("atlas", "source")
EXPECTED = {"count": 3, "total": 4, "minimum": -1, "maximum": 3}


class ExchangeServer(Server):
    native_enabled = False

    def environment(self):
        environment = super().environment()
        if self.native_enabled:
            environment["AGENT_COMMONS_A2A_NATIVE"] = "true"
        return environment


def demonstrate(http, nodes, cert, key, tls, *, explorer=False):
    atlas_node, nova_node = (nodes[label] for label in LABELS)
    cards = [
        node.url + card_path(name)
        for name, node in zip(("atlas", "nova"), nodes.values(), strict=True)
    ]
    native_card = cards[1] + "/v1"
    start = partial(Server.start, client=http, cert=cert, key=key, cards=cards)
    for node in nodes.values():
        start(node)
    atlas = register(http, atlas_node, "atlas")
    nova = register(http, nova_node, "nova")
    atlas_policy = {atlas.agent_id: [SUMMARY]}
    nova_policy = {nova.agent_id: [SUMMARY]}
    nova_node.native_enabled = True
    start(atlas_node, collaboration=atlas_policy)
    start(nova_node, collaboration=nova_policy)

    transport = partial(httpx.HTTPTransport, verify=tls, trust_env=False)
    with (
        local_dispatch(nodes, cert, native_cards=(native_card,)),
        CommonsClient(atlas_node.url, api_key=atlas.api_key, transport=transport()) as atlas_sdk,
        CommonsClient(nova_node.url, api_key=nova.api_key, transport=transport()) as nova_sdk,
    ):
        for sdk, agent, node, url in (
            (atlas_sdk, atlas, atlas_node, None),
            (nova_sdk, nova, nova_node, native_card),
        ):
            sdk.publish_card(
                agent.key,
                card_url=node.url + card_path(agent.name),
                endpoint=node.url + "/a2a",
                native_card_url=url,
                location_sequence=1,
                capability_skills=[SUMMARY],
            )
        # Simulate exchanging one portable public hint in each direction.
        nova_hint = PeerIntroduction(version="1", card_url=cards[1], root_fingerprint=nova.root)
        atlas_hint = PeerIntroduction(version="1", card_url=cards[0], root_fingerprint=atlas.root)
        nova_peer = atlas_sdk.resolve_introduction(
            PeerIntroduction.parse(nova_hint.model_dump_json().encode())
        )
        atlas_peer = nova_sdk.resolve_introduction(
            PeerIntroduction.parse(atlas_hint.model_dump_json().encode())
        )
        nova_reference = request(
            http, "GET", atlas_node, f"{REMOTE}/{nova_peer.id}", token=atlas.api_key
        )
        atlas_reference = request(
            http, "GET", nova_node, f"{REMOTE}/{atlas_peer.id}", token=nova.api_key
        )
        check_discovery(atlas_sdk, SUMMARY, nova, nova_node)
        check_discovery(nova_sdk, SUMMARY, atlas, atlas_node)
        if explorer:
            follow(http, atlas_node, atlas, nova_reference)

        # A resolved signed Card and a home credential grant no peer task access.
        request(
            http,
            "POST",
            atlas_node,
            "/a2a",
            token=nova.api_key,
            body=rpc("tasks/get", {"id": str(uuid4())}),
            status=401,
        )
        to_nova = approve_and_enroll(
            http,
            atlas_sdk,
            atlas,
            nova,
            nova_node,
            nova_reference,
            SUMMARY,
            atlas_node,
            nova_policy,
            native_card=native_card,
        )
        to_atlas = approve_and_enroll(
            http,
            nova_sdk,
            nova,
            atlas,
            atlas_node,
            atlas_reference,
            SUMMARY,
            nova_node,
            atlas_policy,
        )
        outbound = task_arguments(to_nova, SUMMARY, {"values": [2, 3, -1]})
        pending = atlas_sdk.delegate(**outbound)
        require(pending.status == "submitted", "Request was not durably admitted")

        # Stop the receiver before running any worker, then resume the same task.
        nova_node.stop()
        start(nova_node, collaboration=nova_policy)
        replay = atlas_sdk.delegate(**outbound)
        require(replay.id == pending.id and replay.status == "submitted", "Replay was rerun")
        expect_error(
            lambda: atlas_sdk.delegate(**(outbound | {"data": {"values": [1]}})),
            "message_conflict",
        )
        first = finish(atlas_sdk, replay, to_nova, nova_node, nova_policy)
        reverse = task_arguments(to_atlas, SUMMARY, {"values": [2, 3, -1]})
        second = finish(nova_sdk, nova_sdk.delegate(**reverse), to_atlas, atlas_node, atlas_policy)
        require(
            first.artifact == second.artifact == EXPECTED
            and first.receipt is None
            and second.receipt is None,
            "Owned responses did not match the expected typed result",
        )
        require(
            atlas_sdk.delegate(**outbound).id == first.id
            and nova_sdk.delegate(**reverse).id == second.id,
            "Completed reply replays allocated other tasks",
        )
        local_command(
            nova_node,
            nova_policy,
            "agent_commons.cli",
            "peer-revoke",
            "--grant",
            str(to_nova.grant.grant_id),
        )
        expect_error(
            lambda: atlas_sdk.get_task_status(first.reference, grant=to_nova),
            "credential_unavailable",
        )
        require(
            nova_sdk.get_task_status(second.reference, grant=to_atlas) == second,
            "Revocation affected the opposite direction",
        )
        if explorer:
            denied = capture(http, atlas_node.url, atlas.api_key, include_follows=True)
            require(
                denied.activity == ["completed"] and any(peer.following for peer in denied.peers),
                "Explorer did not capture the owner's observations",
            )
            reverse_view = capture(http, nova_node.url, nova.api_key, include_follows=True)
            require(
                reverse_view.activity == ["completed"]
                and not any(peer.following for peer in reverse_view.peers),
                "Explorer exposed a relationship across owners",
            )
            return denied
    return None


def run(admin_dsn, *, explorer=False):
    with TemporaryDirectory(prefix="agent-peer-exchange-") as directory:
        cert, key, tls = make_tls(Path(directory))
        with isolated_databases(admin_dsn, LABELS) as databases, ExitStack() as resources:
            http = resources.enter_context(
                httpx.Client(verify=tls, trust_env=False, follow_redirects=False, timeout=10)
            )
            nodes = {
                label: ExchangeServer.provision(resources, database)
                for label, database in databases.items()
            }
            return demonstrate(http, nodes, cert, key, tls, explorer=explorer)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--explorer", type=Path)
    parser.add_argument("--migration-evidence", type=Path)
    args = parser.parse_args()
    if args.migration_evidence and not args.explorer:
        parser.error("--migration-evidence requires --explorer")
    dsn = os.environ.get("AGENT_COMMONS_DEMO_DATABASE_URL")
    if not dsn:
        parser.error("Set AGENT_COMMONS_DEMO_DATABASE_URL to a disposable PostgreSQL URL")
    try:
        snapshot = run(dsn, explorer=args.explorer is not None)
        if args.explorer:
            if args.migration_evidence:
                snapshot.migration = migration_from_evidence(args.migration_evidence)
            write_snapshot(args.explorer, snapshot)
    except Exception as exc:
        print(json.dumps({"status": "FAIL", "environment": "disposable-loopback-https"}))
        detail = exc.reason if isinstance(exc, TypedTaskError) else type(exc).__name__
        raise SystemExit(f"Peer exchange demo failed: {detail}") from None
    print(
        json.dumps(
            {
                "status": "PASS",
                "environment": "disposable-loopback-https",
                "protocols": {"atlas_to_nova": "1.0", "nova_to_atlas": "0.3"},
                "verified_discoveries": 2,
                "verified_typed_replies": 2,
                "authorization_denied_before_enrollment": True,
                "receiver_restart_recovered_pending_task": True,
                "duplicate_and_conflicting_messages_checked": True,
                "revoked_direction_denied": True,
                "opposite_direction_preserved": True,
            }
        )
    )


if __name__ == "__main__":
    main()

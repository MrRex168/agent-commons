"""Exercise the trust lifecycle over disposable local HTTPS processes."""

import argparse
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Literal
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agent_commons.accountability import (
    CapabilityProof,
    ExportSelection,
    ReceiptProof,
    VerificationContext,
    verify_accountability_bundle,
)
from agent_commons.authority import inline_authority
from agent_commons.client import CommonsClient
from agent_commons.outbound_a2a import BoundGrant, DestinationApproval
from agent_commons.receipts import ReceiptContext, verify_execution_receipt
from agent_commons.trust_protocol import (
    ReceiptCriteria,
    ReceiptImport,
    TrustPolicy,
    TrustTarget,
)
from scripts.agent_collaboration_live import expect_error, local_command, local_dispatch
from scripts.agent_internet_live import (
    AGENTS,
    card_path,
    publish,
    register,
    request,
    require,
    resolve,
    rpc,
)
from scripts.agent_internet_live_support import Server, isolated_databases, make_tls

SKILL = "analysis.summary@1"
SCOPES = ["message/send", "tasks/get", "a2a/1.0"]
VALUES = {"values": [2, 3, -1]}
EXPECTED = {"count": 3, "total": 4, "minimum": -1, "maximum": 3}
LABELS = ("atlas", "source", "orion")
NAMES = ("atlas", "nova", "orion")


class TrustServer(Server):
    trust_executor = False

    def environment(self) -> dict[str, str]:
        return super().environment() | (
            {
                "AGENT_COMMONS_A2A_NATIVE": "true",
                "AGENT_COMMONS_EXECUTION_RECEIPTS": "true",
                "AGENT_COMMONS_SCOPED_AUTHORITY_ISSUANCE": "true",
            }
            if self.trust_executor
            else {}
        )


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_03_ms: float = Field(ge=0)
    receipt_10_ms: float = Field(ge=0)
    signer_round_trip_ms: float = Field(ge=0)
    signer_unavailable_ms: float = Field(ge=0)
    signing_wait_depth: Literal[4]
    signing_wait_fifth_queued: Literal[True]
    concurrent_import_ms: float = Field(ge=0)
    concurrent_unique_records: Literal[2]
    evaluation_ms: float = Field(ge=0)
    offline_verification_ms: float = Field(ge=0)


class DemoEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tested_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    environment: Literal["disposable-loopback-https"]
    status: Literal["PASS", "FAIL"]
    profile: Profile | None


def tested_commit() -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"],
        cwd=Path(__file__).resolve().parents[1],
        text=True,
        timeout=5,
    ).strip()


def elapsed(began: float) -> float:
    return round((monotonic() - began) * 1000, 2)


def lineage(http, node, agent):
    return request(http, "GET", node, AGENTS + "/me/identity/lineage", token=agent.api_key)


def policy(root: str, receipt: ReceiptContext) -> TrustPolicy:
    return TrustPolicy(
        version=1,
        subject=root,
        skill=SKILL,
        evidence_types=["capability", "receipt"],
        accepted_issuers=[root],
        max_age_seconds=300,
        receipt_context=ReceiptCriteria(
            audience=receipt.audience,
            caller_root=receipt.caller_root,
            authority_sha256=receipt.authority.digest(),
            task_id=receipt.task_id,
        ),
    )


def approved_grant(
    http, sdk, a, b, requester, executor, reference, skills, native_card, *, agreement_digest=None
):
    caller = resolve(http, executor, b, requester, a.name)
    require(caller["root_fingerprint"] == a.root, "Operator caller root mismatch")
    approval = UUID(
        local_command(
            executor,
            skills,
            "agent_commons.cli",
            "peer-approve",
            "--reference",
            caller["id"],
            "--caller-root",
            a.root,
            "--recipient",
            b.agent_id,
            "--scoped-skill",
            SKILL,
            *(
                ("--require-agreement", "--agreement-sha256", agreement_digest)
                if agreement_digest is not None
                else ()
            ),
            *[part for scope in SCOPES for part in ("--scope", scope)],
        ).removeprefix("Enrollment approval: ")
    )
    authority = inline_authority(UUID(b.agent_id), SKILL, agreement_digest)
    grant = sdk.enroll_dispatch_peer(
        a.key,
        approval_id=approval,
        caller_root=a.root,
        scopes=SCOPES,
        authority=authority,
        destination=DestinationApproval(
            reference_id=UUID(reference["id"]),
            peer_root=b.root,
            controller=reference["current_controller_public_key"],
            recipient_agent_id=UUID(b.agent_id),
            endpoint=executor.url + "/a2a",
            native_card_url=native_card,
        ),
    )
    return approval, authority, grant


def execute_signed(sdk, executor_sdk, grant, a, b, executor, skills, proof):
    began = monotonic()
    arguments = {
        "skill": SKILL,
        "data": VALUES,
        "message_id": uuid4().hex,
        "deadline": datetime.now(UTC) + timedelta(seconds=19),
    }
    task = sdk.delegate(**arguments, grant=grant, receipt=True)
    local_command(executor, skills, "agent_commons.typed_worker", "--once")
    pending = sdk.get_task_status(task.reference, grant=grant)
    require(
        pending.status == "working" and pending.artifact is None and pending.receipt is None,
        "Result escaped before signing",
    )
    (candidate,) = executor_sdk.pending_execution_receipts()
    require(candidate.task_id == task.id, "Unexpected signing candidate")
    signing = monotonic()
    executor_sdk.sign_execution_receipt(b.key, candidate)
    signer_ms = elapsed(signing)
    completed = sdk.get_task_status(task.reference, grant=grant)
    require(completed.status == "completed" and completed.artifact == EXPECTED, "Wrong result")
    require(completed.receipt is not None, "Receipt absent after successful execution")
    expected = ReceiptContext(
        task_id=task.id,
        message_id=arguments["message_id"],
        caller_root=a.root,
        executor_root=b.root,
        audience=executor.url,
        grant_id=grant.grant.grant_id,
        authority=grant.grant.authority,
        input=VALUES,
        output=EXPECTED,
    )
    result = verify_execution_receipt(completed.receipt, proof.lineage, expected)
    require(result["context_matches"], "Signed receipt did not match the independent context")
    return (
        ReceiptProof(
            version=1,
            kind="receipt",
            signed=completed.receipt,
            lineage=proof.lineage,
            authority=expected.authority,
        ),
        expected,
        elapsed(began),
        signer_ms,
    )


def profile_signing(http, executor_sdk, grant, b, executor, skills):
    # Explicitly target the previously approved fixture origin. These timings
    # are receiver-only and intentionally separate from the SDK capacity profile.
    token = grant.grant.token.get_secret_value()

    def reserve(window):
        body = {
            "message": {
                "kind": "message",
                "role": "user",
                "messageId": uuid4().hex,
                "parts": [
                    {
                        "kind": "data",
                        "data": {
                            "skill": SKILL,
                            "input": VALUES,
                            "authority_digest": grant.grant.authority.digest(),
                            "receipt": True,
                            "deadline": (datetime.now(UTC) + timedelta(seconds=window)).isoformat(),
                        },
                    }
                ],
            },
        }
        response = request(
            http, "POST", executor, "/a2a", token=token, body=rpc("message/send", body)
        )
        return response["result"]["id"]

    def read(task):
        return request(
            http, "POST", executor, "/a2a", token=token, body=rpc("tasks/get", {"id": task})
        )["result"]

    began = monotonic()
    # Respect the documented per-grant rate of two per second.
    sleep(0.55)
    unavailable = reserve(8)
    local_command(executor, skills, "agent_commons.typed_worker", "--once")
    require(len(executor_sdk.pending_execution_receipts()) == 1, "Signer timeout was not staged")
    sleep(max(0, 8.2 - (monotonic() - began - 0.55)))
    local_command(executor, skills, "agent_commons.typed_worker", "--once")
    failed = read(unavailable)
    require(
        failed["status"]["state"] == "failed"
        and "metadata" not in failed
        and "artifacts" not in failed,
        "Unavailable signer published success",
    )
    unavailable_ms = elapsed(began)
    ids = []
    for _ in range(5):
        sleep(0.55)
        ids.append(reserve(19))
        local_command(executor, skills, "agent_commons.typed_worker", "--once")
    candidates = executor_sdk.pending_execution_receipts()
    require(len(candidates) == 4, "Signing wait exceeded the existing worker cap")
    queued = read(ids[-1])["status"]["state"] == "submitted"
    require(queued, "Fifth task did not remain queued at signing saturation")
    for candidate in candidates:
        executor_sdk.sign_execution_receipt(b.key, candidate)
    local_command(executor, skills, "agent_commons.typed_worker", "--once")
    (candidate,) = executor_sdk.pending_execution_receipts()
    require(str(candidate.task_id) == ids[-1], "Queue did not resume after signing")
    executor_sdk.sign_execution_receipt(b.key, candidate)
    return unavailable_ms, len(candidates), queued


def demonstrate(http, nodes, cert, key, tls) -> Profile:
    requester, executor, verifier = (nodes[label] for label in LABELS)
    cards = [node.url + card_path(name) for node, name in zip(nodes.values(), NAMES, strict=True)]
    start = partial(TrustServer.start, client=http, cert=cert, key=key, cards=cards)
    for node in nodes.values():
        start(node)
    a, b, c = [register(http, node, name) for node, name in zip(nodes.values(), NAMES, strict=True)]
    skills = {b.agent_id: [SKILL]}
    executor.trust_executor = True
    start(executor, collaboration=skills)
    publish(http, requester, a, 1)
    native_card = executor.url + card_path(b.name) + "/v1"
    transport = partial(httpx.HTTPTransport, verify=tls, trust_env=False)
    with ExitStack() as stack:
        sdk, b_sdk, c_sdk = [
            stack.enter_context(
                CommonsClient(node.url, api_key=agent.api_key, transport=transport())
            )
            for node, agent in zip(nodes.values(), (a, b, c), strict=True)
        ]
        stack.enter_context(local_dispatch(nodes, cert, native_cards=(native_card,)))
        b_sdk.publish_card(
            b.key,
            card_url=executor.url + card_path(b.name),
            endpoint=executor.url + "/a2a",
            native_card_url=native_card,
            location_sequence=1,
            capability_skills=[SKILL],
        )
        reference = resolve(http, requester, a, executor, b.name)
        (verified,) = sdk.discover_capability_evidence(UUID(reference["id"]))
        require(verified.status == "current_self_declaration", "Capability signature unavailable")
        card = request(http, "GET", executor, card_path(b.name))
        sov = next(
            item["params"]
            for item in card["capabilities"]["extensions"]
            if item["uri"] == "urn:agent-commons:extension:sovereign-identity:v2"
        )
        proof = CapabilityProof(
            version=1,
            kind="capability",
            signed=verified.signed,
            lineage=lineage(http, executor, b),
            endpoint=sov["endpointAuthorization"],
        )
        approval, authority, native = approved_grant(
            http, sdk, a, b, requester, executor, reference, skills, native_card
        )
        legacy = BoundGrant.model_validate(
            native.model_dump()
            | {"destination": native.destination.model_dump() | {"native_card_url": None}}
        )
        receipt03, expected03, time03, signing03 = execute_signed(
            sdk, b_sdk, legacy, a, b, executor, skills, proof
        )
        receipt10, expected10, time10, signing10 = execute_signed(
            sdk, b_sdk, native, a, b, executor, skills, proof
        )
        require(native.grant.authority == authority, "Scoped authority changed")
        target = TrustTarget(subject=b.root, skill=SKILL)
        sdk.import_trust_evidence(proof)
        sdk.import_trust_evidence(
            ReceiptImport(
                version=1,
                kind="receipt",
                signed=receipt10.signed,
                lineage=receipt10.lineage,
                expected=expected10,
            )
        )
        sdk.configure_trust_policy(policy(b.root, expected10))
        require(
            {
                item["kind"]
                for item in sdk.evaluate_trust(target)["evidence"]
                if item["policy_accepted"]
            }
            == {"capability", "receipt"},
            "Requester evidence failed",
        )
        bundle = sdk.export_accountability(
            a.key,
            ExportSelection(proofs=[proof, receipt03, receipt10], evaluation_targets=[target]),
        )
        digests = bundle.manifest.evidence_sha256
        context = VerificationContext(
            expected_exporter=a.root, receipts={digests[1]: expected03, digests[2]: expected10}
        )
        offline = monotonic()
        report = verify_accountability_bundle(bundle, context=context)
        offline_ms = elapsed(offline)
        require(
            [item["verification"] for item in report["evidence"]]
            == ["verified", "verified", "verified", "exporter_assertion"],
            "Offline verification did not distinguish assertions",
        )
        require(
            all(item["context"] == "matches" for item in report["evidence"][1:3]),
            "Offline receipt context mismatch",
        )
        resolve(http, verifier, c, executor, b.name)
        c_sdk.configure_trust_policy(policy(b.root, expected10))
        imports = monotonic()
        with ThreadPoolExecutor(2) as pool:
            copies = list(
                pool.map(
                    lambda _: c_sdk.import_accountability(
                        bundle, evidence_digests=[digests[0], digests[2]], context=context
                    ),
                    range(2),
                )
            )
        import_ms = elapsed(imports)
        require(copies[0] == copies[1], "Concurrent imports did not deduplicate")
        evaluate = monotonic()
        require(
            {
                item["kind"]
                for item in c_sdk.evaluate_trust(target)["evidence"]
                if item["policy_accepted"]
            }
            == {"capability", "receipt"},
            "Verifier policy failed",
        )
        evaluation_ms = elapsed(evaluate)
        request(
            http,
            "POST",
            executor,
            "/a2a",
            token=c.api_key,
            body=rpc("tasks/get", {"id": str(expected10.task_id)}),
            status=401,
        )
        timeout, depth, queued = profile_signing(http, b_sdk, legacy, b, executor, skills)
        local_command(
            executor,
            skills,
            "agent_commons.cli",
            "peer-revoke-approval",
            "--approval",
            str(approval),
        )
        expect_error(
            lambda: sdk.delegate(
                **dict(
                    grant=native,
                    skill=SKILL,
                    data=VALUES,
                    receipt=True,
                    message_id=uuid4().hex,
                    deadline=datetime.now(UTC) + timedelta(seconds=10),
                )
            ),
            "credential_unavailable",
        )
    return Profile(
        receipt_03_ms=time03,
        receipt_10_ms=time10,
        signer_round_trip_ms=max(signing03, signing10),
        signer_unavailable_ms=timeout,
        signing_wait_depth=depth,
        signing_wait_fifth_queued=queued,
        concurrent_import_ms=import_ms,
        concurrent_unique_records=len(c_sdk_records(copies)),
        evaluation_ms=evaluation_ms,
        offline_verification_ms=offline_ms,
    )


def c_sdk_records(copies):
    return {item["record_id"] for copy in copies for item in copy["evidence"]}


def run(admin_dsn: str, *, server_class=TrustServer, demonstration=demonstrate):
    with TemporaryDirectory(prefix="agent-trust-live-") as directory:
        cert, key, tls = make_tls(Path(directory))
        with isolated_databases(admin_dsn, LABELS) as databases, ExitStack() as resources:
            http = resources.enter_context(
                httpx.Client(verify=tls, trust_env=False, follow_redirects=False, timeout=10)
            )
            nodes = {
                label: server_class.provision(resources, database)
                for label, database in databases.items()
            }
            return demonstration(http, nodes, cert, key, tls)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    commit = tested_commit()
    status = "PASS"
    try:
        profile = run(os.environ["AGENT_COMMONS_DEMO_DATABASE_URL"])
    except Exception:
        # Exception strings may contain private HTTP or database context.
        status, profile = "FAIL", None
    evidence = DemoEvidence(
        tested_commit=commit,
        environment="disposable-loopback-https",
        status=status,
        profile=profile,
    )
    print(evidence.model_dump_json())
    if status == "FAIL":
        raise SystemExit(1)


if __name__ == "__main__":
    main()

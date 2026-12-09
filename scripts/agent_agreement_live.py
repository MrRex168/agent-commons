"""Exercise M3 agreements on the isolated Agent Trust Live HTTPS fixture."""

import argparse
import json
import os
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from typing import Literal
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agent_commons.accountability import (
    CapabilityProof,
    ExportSelection,
    VerificationContext,
    verify_accountability_bundle,
)
from agent_commons.agreements import (
    AgreementTerms,
    ExecutionLimits,
    ServiceDescriptor,
    SignedAgreement,
    sign_agreement,
    verify_current_agreement,
)
from agent_commons.capability_evidence import schema_digests
from agent_commons.client import CommonsClient, CommonsError
from agent_commons.endpoint_authorization import SignedEndpointAuthorization
from agent_commons.lineage_protocol import PortableIdentityLineage
from agent_commons.outbound_a2a import BoundGrant
from agent_commons.trust_protocol import ReceiptImport, TrustPolicy, TrustTarget
from agent_commons.usage_evidence import UsageEvidence
from scripts.agent_collaboration_live import local_command, local_dispatch
from scripts.agent_internet_live import card_path, publish, register, request, require, resolve, rpc
from scripts.agent_trust_live import (
    LABELS,
    NAMES,
    SKILL,
    VALUES,
    TrustServer,
    approved_grant,
    execute_signed,
    policy,
    run,
    tested_commit,
)


class AgreementServer(TrustServer):
    def environment(self) -> dict[str, str]:
        environment = super().environment()
        if self.trust_executor:
            environment["AGENT_COMMONS_AGREEMENT_EXECUTION"] = "true"
        return environment


class UsageServer(AgreementServer):
    def environment(self) -> dict[str, str]:
        environment = super().environment()
        if self.trust_executor:
            environment["AGENT_COMMONS_USAGE_ACCOUNTING"] = "true"
        return environment


class UsageProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nova_units: Literal[2]
    orion_verified_units: Literal[2]
    historical_units_preserved: Literal[True]


class AgreementProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    protocols: tuple[Literal["0.3"], Literal["1.0"]]
    completed_receipts: Literal[2]
    input_limit_rejected: Literal[True]
    wrong_authority_rejected: Literal[True]
    private_read_verified: Literal[True]
    independent_context_verified: Literal[True]
    independent_policy_verified: Literal[True]
    revoked_submission_rejected: Literal[True]
    unpublished_receipt_rejected: Literal[True]
    completed_receipt_retained: Literal[True]
    historical_replay_preserved: Literal[True]
    usage: UsageProfile | None = None


class AgreementEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tested_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    environment: Literal["disposable-loopback-https"]
    status: Literal["PASS", "FAIL"]
    profile: AgreementProfile | None


def location(reference):
    require(
        reference["lineage_verified"]
        and reference["endpoint_authorization_status"] == "authorized",
        "Verified sovereign location unavailable",
    )
    return next(
        item["params"]
        for item in reference["card_snapshot"]["capabilities"]["extensions"]
        if item["uri"] == "urn:agent-commons:extension:sovereign-identity:v2"
    )


def make_agreement(descriptor, atlas, nova, origin, caller_location, provider_location):
    now = int(datetime.now(UTC).timestamp())
    terms = AgreementTerms(
        version=1,
        agreement_id=str(uuid4()),
        revision=1,
        supersedes_sha256=None,
        service_sha256=descriptor.digest(),
        caller_root=atlas.root,
        executor_root=nova.root,
        caller_epoch=caller_location["identitySequence"],
        executor_epoch=provider_location["identitySequence"],
        audience=origin,
        executor_location_sequence=provider_location["endpointAuthorization"]["authorization"][
            "location_sequence"
        ],
        skill=descriptor.skill,
        input_schema_sha256=descriptor.input_schema_sha256,
        output_schema_sha256=descriptor.output_schema_sha256,
        purpose="inline-summary",
        resource=f"inline:{nova.agent_id}",
        limits=descriptor.supported_limits,
        valid_from=now - 1,
        valid_until=now + 300,
    )
    # Exchange serialized terms so each signer validates its own immutable copy.
    wire = terms.model_dump_json().encode()
    return SignedAgreement(
        terms=terms,
        caller_signature=sign_agreement(AgreementTerms.from_wire(wire), "caller", atlas.key),
        executor_signature=sign_agreement(AgreementTerms.from_wire(wire), "executor", nova.key),
    )


def operator_accept(executor, skills, cert, cards, nova, caller, descriptor, agreement):
    terms = agreement.terms
    fixture_env = {
        "SSL_CERT_FILE": str(cert),
        "AGENT_INTERNET_LIVE_CARDS": json.dumps(cards),
        "AGENT_INTERNET_LIVE_LINKS": "[]",
    }
    command = partial(
        local_command, executor, skills, "scripts.agent_internet_live_app", fixture_env=fixture_env
    )
    identity = (
        "--recipient",
        nova.agent_id,
        "--agreement",
        terms.agreement_id,
        "--digest",
        terms.digest(),
    )
    with TemporaryDirectory(prefix="agreement-live-private-") as directory:
        service_path = Path(directory) / "service.json"
        document = Path(directory) / "agreement.json"
        for path, model in ((service_path, descriptor), (document, agreement)):
            with path.open("x", encoding="utf-8") as stream:
                path.chmod(0o600)
                stream.write(model.model_dump_json())
        require(
            command(
                "agreement-accept",
                "--recipient",
                nova.agent_id,
                "--reference",
                caller["id"],
                "--caller-root",
                terms.caller_root,
                "--service",
                str(service_path),
                "--document",
                str(document),
            )
            == f"Accepted agreement: {terms.digest()}",
            "Operator failed to accept the exact digest",
        )
        require(
            command("agreement-activate", *identity) == "Agreement activated.",
            "Operator did not activate the accepted revision",
        )
    return identity


def submission(grant, *, message=None, deadline=None, **overrides):
    data = {
        "skill": SKILL,
        "input": VALUES,
        "deadline": (deadline or datetime.now(UTC) + timedelta(seconds=18)).isoformat(),
        "authority_digest": grant.grant.authority.digest(),
        "receipt": True,
    } | overrides
    return rpc(
        "message/send",
        {
            "message": {
                "kind": "message",
                "role": "user",
                "messageId": message or uuid4().hex,
                "parts": [{"kind": "data", "data": data}],
            }
        },
    )


def verify_as_orion(
    http,
    observer,
    orion,
    requester,
    atlas,
    executor,
    nova,
    verifier_sdk,
    descriptor,
    agreement,
    bundle,
    contexts,
    usage_proofs=(),
):
    caller = location(resolve(http, observer, orion, requester, atlas.name))
    provider = location(resolve(http, observer, orion, executor, nova.name))
    # Orion derives the authority from separately received terms and its own reference data.
    authority = verify_current_agreement(
        SignedAgreement.from_wire(agreement.model_dump_json().encode()),
        service=ServiceDescriptor.from_wire(descriptor.model_dump_json().encode()),
        caller_lineage=PortableIdentityLineage.model_validate(caller["lineage"]),
        executor_lineage=PortableIdentityLineage.model_validate(provider["lineage"]),
        executor_location=SignedEndpointAuthorization.model_validate(
            provider["endpointAuthorization"]
        ).authorization,
        audience=executor.url,
        recipient=UUID(nova.agent_id),
        now=datetime.now(UTC),
        predecessor=None,
    )
    require(all(ctx.authority == authority for ctx in contexts), "Receipt authority differs")
    if usage_proofs:
        lineage = PortableIdentityLineage.model_validate(provider["lineage"])
        for evidence, expected in zip(usage_proofs, contexts, strict=True):
            evidence.verify(lineage, expected.model_copy(update={"authority": authority}))
        require(
            len({proof.signed.receipt.task_id for proof in usage_proofs}) == len(contexts),
            "Usage export repeated a task",
        )
    digests = bundle.manifest.evidence_sha256
    evidence_context = VerificationContext(
        expected_exporter=atlas.root,
        receipts={
            digests[1]: contexts[0].model_copy(update={"authority": authority}),
            digests[2]: contexts[1].model_copy(update={"authority": authority}),
        },
    )
    result = verify_accountability_bundle(bundle, context=evidence_context)
    require(
        [item["verification"] for item in result["evidence"]]
        == ["verified"] * 3 + ["exporter_assertion"]
        and all(item["context"] == "matches" for item in result["evidence"][1:3]),
        "Orion could not verify agreement-bound receipt evidence",
    )
    # Import capability only. Orion makes an owner-local policy decision and receives no task grant.
    verifier_sdk.import_accountability(
        bundle, evidence_digests=[digests[0]], context=evidence_context
    )
    verifier_sdk.configure_trust_policy(
        TrustPolicy(
            version=1,
            subject=nova.root,
            skill=SKILL,
            evidence_types=["capability"],
            accepted_issuers=[nova.root],
            max_age_seconds=180,
        )
    )
    evaluation = verifier_sdk.evaluate_trust(TrustTarget(subject=nova.root, skill=SKILL))
    require(
        {item["kind"] for item in evaluation["evidence"] if item["policy_accepted"]}
        == {"capability"},
        "Orion did not apply its own policy",
    )
    request(
        http,
        "POST",
        executor,
        "/a2a",
        token=orion.api_key,
        body=rpc("tasks/get", {"id": str(contexts[0].task_id)}),
        status=401,
    )


def check_revocation(
    http, executor, skills, operator_identity, grant, nova, executor_sdk, original_receipt
):
    token = grant.grant.token.get_secret_value()

    def post(*, body, status=200):
        # Pace fixture verification against the existing per-grant quota.
        sleep(0.55)
        return request(http, "POST", executor, "/a2a", token=token, body=body, status=status)

    require(
        post(body=submission(grant, input={"values": list(range(64))}))["error"]["code"] == -32602,
        "Negotiated input size was not enforced",
    )
    post(body=submission(grant, authority_digest="0" * 64), status=403)
    pending = post(body=submission(grant))["result"]
    local_command(executor, skills, "agent_commons.typed_worker", "--once")
    (candidate,) = executor_sdk.pending_execution_receipts()
    require(str(candidate.task_id) == pending["id"], "Expected signed work in progress")
    local_command(executor, skills, "agent_commons.cli", "agreement-revoke", *operator_identity)
    post(body=submission(grant), status=403)
    try:
        executor_sdk.sign_execution_receipt(nova.key, candidate)
    except CommonsError as exc:
        require(exc.status == 409, "The revoked publication did not fail at the receipt fence")
    else:
        raise RuntimeError("Revoked agreement allowed unpublished success")
    rejected = post(body=rpc("tasks/get", {"id": pending["id"]}))["result"]
    require(
        rejected["status"]["state"] == "rejected"
        and "artifacts" not in rejected
        and "metadata" not in rejected,
        "Revoked task exposed an artifact or receipt",
    )
    original = original_receipt.signed.receipt
    historic = post(body=rpc("tasks/get", {"id": str(original.task_id)}))["result"]
    require(
        historic["status"]["state"] == "completed"
        and historic["metadata"]["agentCommonsExecutionReceipt"]
        == original_receipt.signed.model_dump(mode="json"),
        "Completed receipt changed after revocation",
    )
    replay = post(body=submission(grant, message=original.message_id, deadline=original.deadline))[
        "result"
    ]
    require(replay == historic, "Unchanged replay did not return the original terminal evidence")


def demonstrate(http, nodes, cert, key, tls) -> AgreementProfile:
    requester, executor, observer = (nodes[label] for label in LABELS)
    cards = [node.url + card_path(name) for node, name in zip(nodes.values(), NAMES, strict=True)]
    for node in nodes.values():
        node.start(http, cert, key, cards)
    atlas, nova, orion = [
        register(http, node, name) for node, name in zip(nodes.values(), NAMES, strict=True)
    ]
    skills = {nova.agent_id: [SKILL]}
    executor.trust_executor = True
    executor.start(http, cert, key, cards, collaboration=skills)
    publish(http, requester, atlas, 1)
    native_card = executor.url + card_path(nova.name) + "/v1"

    with local_dispatch(nodes, cert, native_cards=(native_card,)), ExitStack() as stack:
        sdk, executor_sdk, verifier_sdk = [
            stack.enter_context(
                CommonsClient(
                    node.url,
                    api_key=agent.api_key,
                    transport=httpx.HTTPTransport(verify=tls, trust_env=False),
                )
            )
            for node, agent in zip(nodes.values(), (atlas, nova, orion), strict=True)
        ]
        executor_sdk.publish_card(
            nova.key,
            card_url=executor.url + card_path(nova.name),
            endpoint=executor.url + "/a2a",
            native_card_url=native_card,
            location_sequence=1,
            capability_skills=[SKILL],
        )
        reference = resolve(http, requester, atlas, executor, nova.name)
        (verified,) = sdk.discover_capability_evidence(UUID(reference["id"]))
        claim = verified.signed.declaration
        require(
            verified.status == "current_self_declaration"
            and claim.subject_root == nova.root
            and claim.skill == SKILL,
            "Service provider capability unavailable",
        )
        provider = location(reference)
        proof = CapabilityProof(
            version=1,
            kind="capability",
            signed=verified.signed,
            lineage=provider["lineage"],
            endpoint=provider["endpointAuthorization"],
        )
        input_digest, output_digest = schema_digests(SKILL)
        offered = ServiceDescriptor(
            version=1,
            service_id="summary",
            revision=1,
            provider_root=nova.root,
            skill=SKILL,
            input_schema_sha256=input_digest,
            output_schema_sha256=output_digest,
            execution="isolated-inline",
            supported_limits=ExecutionLimits(
                max_input_bytes=32, max_output_bytes=128, max_execution_seconds=8
            ),
        )
        descriptor = ServiceDescriptor.from_wire(offered.model_dump_json().encode())
        require(
            (
                descriptor.provider_root,
                descriptor.skill,
                descriptor.input_schema_sha256,
                descriptor.output_schema_sha256,
            )
            == (
                claim.subject_root,
                claim.skill,
                claim.input_schema_sha256,
                claim.output_schema_sha256,
            ),
            "Offered descriptor did not match Nova's current signed capability",
        )
        caller = resolve(http, executor, nova, requester, atlas.name)
        agreement = make_agreement(
            descriptor, atlas, nova, executor.url, location(caller), provider
        )
        operator_identity = operator_accept(
            executor, skills, cert, cards, nova, caller, descriptor, agreement
        )
        private_path = "/api/v1/agreements/" + agreement.terms.agreement_id
        private = request(http, "GET", executor, private_path, token=nova.api_key)
        require(
            private["status"] == "active" and private["digest"] == agreement.terms.digest(),
            "Private read did not match the accepted head",
        )
        request(http, "GET", executor, private_path, status=401)
        request(http, "GET", executor, private_path, token=orion.api_key, status=401)
        _, authority, native = approved_grant(
            http,
            sdk,
            atlas,
            nova,
            requester,
            executor,
            reference,
            skills,
            native_card,
            agreement_digest=agreement.terms.digest(),
        )
        legacy = BoundGrant.model_validate(
            native.model_dump()
            | {"destination": native.destination.model_dump() | {"native_card_url": None}}
        )
        pairs = [
            execute_signed(sdk, executor_sdk, grant, atlas, nova, executor, skills, proof)
            for grant in (legacy, native)
        ]
        receipts = [entry[0] for entry in pairs]
        contexts = [entry[1] for entry in pairs]
        for receipt in receipts:
            payload = receipt.signed.receipt
            require(
                payload.agreement_sha256 == agreement.terms.digest()
                and payload.authority_sha256 == authority.digest()
                and (payload.prepared_at - payload.started_at).total_seconds()
                <= descriptor.supported_limits.max_execution_seconds,
                "Receipt did not match the agreement or execution budget",
            )
        target = TrustTarget(subject=nova.root, skill=SKILL)
        sdk.import_trust_evidence(proof)
        sdk.import_trust_evidence(
            ReceiptImport(
                version=1,
                kind="receipt",
                signed=receipts[1].signed,
                lineage=receipts[1].lineage,
                expected=contexts[1],
            )
        )
        sdk.configure_trust_policy(policy(nova.root, contexts[1]))
        require(
            {
                item["kind"]
                for item in sdk.evaluate_trust(target)["evidence"]
                if item["policy_accepted"]
            }
            == {"capability", "receipt"},
            "Atlas could not evaluate its own receipt policy",
        )
        bundle = sdk.export_accountability(
            atlas.key, ExportSelection(proofs=[proof, *receipts], evaluation_targets=[target])
        )
        usage_proofs = ()
        usage_rows = []
        if isinstance(executor, UsageServer):
            path = "/api/v1/agents/me/usage"
            usage_rows = request(http, "GET", executor, path, token=nova.api_key)["items"]
            require(
                len(usage_rows) == 2
                and sum(row["units"] for row in usage_rows) == 2
                and {row["task_id"] for row in usage_rows}
                == {str(context.task_id) for context in contexts},
                "Nova's private usage did not match the two completed tasks",
            )
            usage_proofs = tuple(
                UsageEvidence.model_validate(
                    request(
                        http,
                        "GET",
                        executor,
                        f"{path}/{context.task_id}/evidence",
                        token=nova.api_key,
                    )
                )
                for context in contexts
            )
            request(
                http,
                "GET",
                executor,
                f"{path}/{contexts[0].task_id}/evidence",
                token=orion.api_key,
                status=401,
            )
        verify_as_orion(
            http,
            observer,
            orion,
            requester,
            atlas,
            executor,
            nova,
            verifier_sdk,
            descriptor,
            agreement,
            bundle,
            contexts,
            usage_proofs,
        )
        check_revocation(
            http, executor, skills, operator_identity, legacy, nova, executor_sdk, receipts[0]
        )
        if usage_proofs:
            require(
                request(http, "GET", executor, path, token=nova.api_key)["items"] == usage_rows,
                "Revocation or replay changed historical usage",
            )

    return AgreementProfile(
        protocols=("0.3", "1.0"),
        completed_receipts=2,
        input_limit_rejected=True,
        wrong_authority_rejected=True,
        private_read_verified=True,
        independent_context_verified=True,
        independent_policy_verified=True,
        revoked_submission_rejected=True,
        unpublished_receipt_rejected=True,
        completed_receipt_retained=True,
        historical_replay_preserved=True,
        usage=UsageProfile(nova_units=2, orion_verified_units=2, historical_units_preserved=True)
        if usage_proofs
        else None,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usage", action="store_true")
    args = parser.parse_args()
    commit = tested_commit()
    try:
        profile = run(
            os.environ["AGENT_COMMONS_DEMO_DATABASE_URL"],
            server_class=UsageServer if args.usage else AgreementServer,
            demonstration=demonstrate,
        )
    except Exception:
        # Sensitive terms, origins, and bearer credentials must never appear in evidence.
        profile = None
    print(
        AgreementEvidence(
            tested_commit=commit,
            environment="disposable-loopback-https",
            status="PASS" if profile else "FAIL",
            profile=profile,
        ).model_dump_json(exclude={"profile": {"usage"}} if not args.usage else None)
    )
    if profile is None:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

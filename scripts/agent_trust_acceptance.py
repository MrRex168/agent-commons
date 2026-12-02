"""Assemble local Agent Trust Live evidence without granting independent acceptance."""

import argparse
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from scripts.agent_agreement_live import AgreementEvidence
from scripts.agent_trust_live import DemoEvidence, tested_commit


class Workflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    headSha: str = Field(pattern=r"^[0-9a-f]{40}$")
    status: str
    conclusion: str
    url: str = Field(pattern=r"^https://github\.com/MrRex168/agent-commons/actions/runs/[0-9]+$")


def gate(requirement, environment, commit, procedure, result, evidence, limitations, status):
    return dict(
        requirement=requirement,
        environment=environment,
        tested_commit=commit,
        procedure=procedure,
        actual_result=result,
        evidence=evidence,
        limitations=limitations,
        status=status,
    )


def report(commit, demo=None, workflow=None, *, demo_evidence=None, agreement=False):
    if demo is not None and (
        demo.tested_commit != commit
        or (demo.status == "PASS") != (demo.profile is not None)
        or isinstance(demo, AgreementEvidence) != agreement
    ):
        raise ValueError("Local demonstration evidence does not match the tested commit or status")
    if workflow is not None and workflow.headSha != commit:
        raise ValueError("Workflow evidence does not match the tested commit")
    automation_status = "NOT RUN"
    if workflow is not None and workflow.status == "completed":
        automation_status = {"success": "PASS", "failure": "FAIL"}.get(
            workflow.conclusion, "NOT RUN"
        )
    document = {
        "version": 1,
        "reviewed_commit": commit,
        "gates": {
            "automated_repository": gate(
                "Full repository CI including migrations, compatibility, packaging and Docker",
                "GitHub Actions with disposable PostgreSQL",
                workflow.headSha if workflow else None,
                "Inspect the completed workflow and record its run metadata",
                workflow.conclusion
                if workflow and workflow.conclusion
                else "No completed workflow supplied",
                str(workflow.url) if workflow else None,
                "Automated test evidence has local and synthetic network boundaries",
                automation_status,
            ),
            "local_demo": gate(
                (
                    "Three-agent signed agreement lifecycle with A2A 0.3 and native 1.0"
                    if agreement
                    else "Three-agent trust lifecycle with A2A 0.3 and native 1.0"
                ),
                "Disposable loopback HTTPS, three PostgreSQL databases, one harness operator",
                demo.tested_commit if demo else None,
                (
                    "python -m scripts.agent_agreement_live"
                    if agreement
                    else "python -m scripts.agent_trust_live"
                ),
                demo.profile.model_dump(mode="json")
                if demo and demo.profile
                else ("Demonstration returned FAIL" if demo else "No demonstration supplied"),
                demo_evidence,
                "Timing samples are local observations and do not establish capacity",
                demo.status if demo else "NOT RUN",
            ),
            "independent_staging": gate(
                "Independent HTTPS operators, 10/10 default pilot and third-destination migration",
                "Independent public staging",
                None,
                "Run functional, capture and cutover with the staging runbook",
                "No independently operated staging evidence supplied",
                None,
                "Requires maintainer authorization, independent operators and approved origins",
                "BLOCKED",
            ),
            "independent_security": gate(
                "Independent trust-lifecycle security matrix, restore, outage and noise drills",
                "Independent public staging",
                None,
                "Run the security matrix and the staging failure drills",
                "No independently witnessed security results supplied",
                None,
                "Requires isolated operator-approved staging and operator evidence",
                "BLOCKED",
            ),
            "independent_capacity": gate(
                "At least 297/300 in 60s, p95 at most 750ms, correct ownership, "
                "idempotency and at most 1,024 retained tasks",
                "Independent public staging",
                None,
                "Run the approved load profile and storage audit without changing quotas",
                "No independent capacity workload run",
                None,
                "Requires approved staging; local trust timing is a separate profile",
                "BLOCKED",
            ),
        },
        "release_recommendation": "NO-GO pending independent acceptance and maintainer approval",
    }

    if agreement:
        document["profile"] = "agreement"
        document["gates"]["local_agreement_migration"] = gate(
            "Integrated signed agreement successor across receiver migration",
            "Disposable loopback HTTPS",
            None,
            "Existing protocol and lifecycle successor regression tests cover constituent checks",
            "Migration was outside this demo",
            None,
            "No distributed agreement cutover was exercised",
            "NOT RUN",
        )
    return document


def markdown(document: dict) -> str:
    lines = [
        (
            "# Agreement-Bound Collaboration Live acceptance"
            if document.get("profile") == "agreement"
            else "# Agent Trust Live acceptance"
        ),
        "",
        f"Reviewed commit: `{document['reviewed_commit']}`",
    ]
    for name, result in document["gates"].items():
        lines.extend(("", f"## {name.replace('_', ' ').capitalize()} · {result['status']}", ""))
        for field in (
            "requirement",
            "environment",
            "tested_commit",
            "procedure",
            "actual_result",
            "evidence",
            "limitations",
        ):
            value = result[field]
            if isinstance(value, dict):
                value = json.dumps(value, sort_keys=True)
            lines.append(f"- **{field.replace('_', ' ').capitalize()}** — {value or 'Unavailable'}")
    lines.extend(("", f"**{document['release_recommendation']}**", ""))
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", type=Path)
    parser.add_argument("--agreement", action="store_true", help="Read agreement live evidence")
    parser.add_argument("--automation", type=Path)
    parser.add_argument("--markdown", action="store_true")
    args = parser.parse_args()
    try:
        model = AgreementEvidence if args.agreement else DemoEvidence
        demo = None
        if args.demo:
            with args.demo.open("rb") as stream:
                raw = stream.read(16_385)
            if len(raw) > 16_384:
                raise ValueError("Local evidence is too large")
            demo = model.model_validate_json(raw)
        workflow = (
            Workflow.model_validate_json(args.automation.read_bytes()) if args.automation else None
        )
        document = report(
            tested_commit(),
            demo,
            workflow,
            demo_evidence=args.demo.name if args.demo else None,
            agreement=args.agreement,
        )
    except (OSError, ValueError):
        parser.error("Invalid or mismatched local acceptance evidence")
    print(markdown(document) if args.markdown else json.dumps(document, indent=2))


if __name__ == "__main__":
    main()

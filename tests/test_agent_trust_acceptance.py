import pytest

from scripts.agent_trust_acceptance import Workflow, markdown, report
from scripts.agent_trust_live import DemoEvidence, Profile

SHA = "a" * 40


def workflow(**updates):
    return Workflow.model_validate(
        {
            "headSha": SHA,
            "status": "completed",
            "conclusion": "success",
            "url": "https://github.com/MrRex168/agent-commons/actions/runs/1",
            **updates,
        }
    )


def demo(**updates):
    return DemoEvidence.model_validate(
        {
            "tested_commit": SHA,
            "environment": "disposable-loopback-https",
            "status": "PASS",
            "profile": Profile(
                receipt_03_ms=6,
                receipt_10_ms=6,
                signer_round_trip_ms=1,
                signer_unavailable_ms=100,
                signing_wait_depth=4,
                signing_wait_fifth_queued=True,
                concurrent_import_ms=3,
                concurrent_unique_records=2,
                evaluation_ms=2,
                offline_verification_ms=2,
            ),
            **updates,
        }
    )


def test_automation_and_demo_do_not_mark_independent_acceptance_passed():
    result = report(SHA, demo(), workflow(), demo_evidence="local.json")
    assert result["gates"]["automated_repository"]["status"] == "PASS"
    assert result["gates"]["local_demo"]["status"] == "PASS"
    assert result["gates"]["local_demo"]["actual_result"]["signing_wait_depth"] == 4
    assert "Independent capacity · BLOCKED" in markdown(result)
    for name, entry in result["gates"].items():
        if name.startswith("independent_"):
            assert entry["status"] == "BLOCKED"
            assert entry["tested_commit"] is None


def test_missing_and_failed_evidence_are_reported():
    missing = report(SHA)["gates"]
    assert missing["automated_repository"]["status"] == "NOT RUN"
    assert missing["local_demo"]["status"] == "NOT RUN"
    failed = report(SHA, demo(status="FAIL", profile=None), workflow(conclusion="failure"))["gates"]
    assert failed["automated_repository"]["status"] == "FAIL"
    assert failed["local_demo"]["status"] == "FAIL"


@pytest.mark.parametrize("invalid", ["demo_commit", "ci_commit", "pass_without_profile"])
def test_mismatched_evidence_is_rejected(invalid):
    recorded_demo, recorded_ci = demo(), workflow()
    if invalid == "demo_commit":
        recorded_demo = demo(tested_commit="c" * 40)
    elif invalid == "ci_commit":
        recorded_ci = workflow(headSha="c" * 40)
    else:
        recorded_demo = demo(profile=None)
    with pytest.raises(ValueError, match="evidence does not match"):
        report(SHA, recorded_demo, recorded_ci)


def test_agreement_report_keeps_migration_and_independent_gates_unpassed():
    from scripts.agent_agreement_live import AgreementEvidence, AgreementProfile

    profile = AgreementProfile(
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
    )
    recording = AgreementEvidence(
        tested_commit=SHA, environment="disposable-loopback-https", status="PASS", profile=profile
    )
    result = report(SHA, recording, workflow(), agreement=True)
    assert result["gates"]["local_demo"]["status"] == "PASS"
    assert result["gates"]["local_demo"]["actual_result"]["completed_receipts"] == 2
    assert result["gates"]["local_agreement_migration"]["status"] == "NOT RUN"
    assert "Agreement-Bound Collaboration Live" in markdown(result)
    assert all(
        entry["status"] == "BLOCKED"
        for key, entry in result["gates"].items()
        if key.startswith("independent_")
    )
    with pytest.raises(ValueError, match="evidence does not match"):
        report(SHA, recording)
    with pytest.raises(ValueError):
        AgreementProfile.model_validate(profile.model_dump() | {"private_terms": "not evidence"})


def test_missing_or_failed_agreement_demo_has_no_success_profile():
    from scripts.agent_agreement_live import AgreementEvidence

    failed = AgreementEvidence(
        tested_commit=SHA, environment="disposable-loopback-https", status="FAIL", profile=None
    )
    assert report(SHA, agreement=True)["gates"]["local_demo"]["status"] == "NOT RUN"
    assert report(SHA, failed, agreement=True)["gates"]["local_demo"]["status"] == "FAIL"

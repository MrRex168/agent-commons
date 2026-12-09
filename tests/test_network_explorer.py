import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from scripts.agent_internet_dashboard import create_app, render_explorer
from scripts.network_explorer_evidence import capture, diagnostics_from_report, write_snapshot

ROOT = "sha256:" + "a" * 64
ORIGIN = "https://owner.example"
SECRET = "private-marker-not-for-evidence"


def wire(request, data, status=200):
    return httpx.Response(
        status, stream=httpx.ByteStream(json.dumps(data).encode()), request=request
    )


def record(now):
    return dict(
        id=str(uuid4()),
        caller_root=ROOT,
        peer_root=ROOT,
        task_id=str(uuid4()),
        skill="analysis.summary@1",
        execution_origin=SECRET,
        status="failed",
        submitted_at=now.isoformat(),
        completed_at=None,
        artifact_digest=None,
        endpoint=SECRET,
        identity_sequence=0,
        location_sequence=1,
        location_digest="b" * 64,
        verified_at=now.isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(),
    )


def test_capture_projects_owner_data_without_publishing_private_source_fields(tmp_path):
    now = datetime.now(UTC)
    task = record(now)
    routes = []

    def response(request):
        assert request.url.host == "owner.example"
        routes.append(request.url.path)
        if request.headers.get("authorization") != "Bearer owner":
            return wire(request, {"detail": SECRET}, 401)
        match request.url.path:
            case "/api/v1/agents/discovery/remote":
                if skill := request.url.params.get("skill_exact"):
                    rows = [{"root_fingerprint": ROOT}] if skill == "analysis.summary@1" else []
                    return wire(request, {"agents": rows, "next_cursor": None})
                return wire(
                    request,
                    {
                        "agents": [
                            {
                                "name": SECRET,
                                "root_fingerprint": ROOT,
                                "lineage_verified": True,
                                "identity_verified": True,
                                "a2a_url": f"https://peer.example/{SECRET}",
                                "resolved_at": now.isoformat(),
                                "endpoint_authorization_status": "authorized",
                                "skills": [{"id": "text-statistics"}, {"id": SECRET}],
                            }
                        ],
                        "next_cursor": SECRET,
                    },
                )
            case "/api/v1/agents/collaboration/history":
                return wire(request, {"records": [task], "next_cursor": None})
            case "/api/v1/agents/me/usage":
                return wire(
                    request, {"items": [{"units": 1, "signed": SECRET}], "next_cursor": None}
                )
            case "/api/v1/agents/relationships":
                return wire(
                    request, [{"kind": "follow", "remote_root_fingerprint": ROOT, "id": SECRET}]
                )
        pytest.fail("Unexpected request")

    with httpx.Client(transport=httpx.MockTransport(response), trust_env=False) as client:
        snapshot = capture(client, ORIGIN, "owner", include_usage=True, include_follows=True)
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            capture(client, ORIGIN, "other")
    assert len(routes) == 7
    path = tmp_path / "snapshot.json"
    write_snapshot(path, snapshot)
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        write_snapshot(path, snapshot)
    response = TestClient(create_app(path)).get("/")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    for text in (
        "Authorized at capture",
        "other capabilities",
        "analysis.summary@1",
        "failed: 1",
        "Latest sampled owner task · failed",
        "Following",
        "1 receipt-backed units",
        "Migration outcome · Unknown",
    ):
        assert text in response.text
    for private in (SECRET, task["id"], task["task_id"], "peer.example"):
        assert private not in path.read_text()
        assert private not in response.text
    stale = render_explorer(snapshot, now=now + timedelta(minutes=6))
    assert "Stale observation" in stale
    assert snapshot.peers[0].route_digest not in stale


@pytest.mark.parametrize("protocol,version", [("typed A2A 0.3", "0.3"), ("native A2A 1.0", "1.0")])
def test_diagnostics_keep_quota_transport_task_and_cutoff_failures_separate(protocol, version):
    raw = {
        "protocol": protocol,
        "scheduled_pairs": 10,
        "calls_attempted": 16,
        "successful_call_p95_ms": 200,
        "outcomes": {
            "completed": 3,
            "completed_late": 1,
            "missed_start_slot": 1,
            "failed": 2,
            "send_failed": 2,
            "get_failed": 1,
        },
        "sdk_failures": [
            {"outcome": 429, "errno": None, "stage": "sdk_protected_refresh", "count": 1},
            {"outcome": "transport", "errno": 28, "stage": "sdk_task_https", "count": 1},
            {"outcome": 503, "errno": None, "count": 1},
        ],
    }
    report = diagnostics_from_report(raw)
    assert (report.protocol, report.quota_rejections, report.transport_failures) == (version, 1, 1)
    assert (report.failed_tasks, report.other_request_failures) == (2, 1)
    assert (report.missed_starts, report.late_pairs) == (1, 1)
    assert report.failure_stages == {"home refresh": 1, "task transport": 1, "unknown": 1}
    raw["calls_attempted"] = 15
    with pytest.raises(ValueError):
        diagnostics_from_report(raw)


def test_malformed_snapshot_is_unavailable_instead_of_rendering_untrusted_fields(tmp_path):
    path = tmp_path / "snapshot.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "network-explorer",
                "captured_at": "2026-12-09T00:00:00Z",
                "peers": [],
                "peers_partial": False,
                "activity": [],
                "activity_partial": False,
                "credentials": SECRET,
            }
        )
    )
    response = TestClient(create_app(path)).get("/")
    assert response.status_code == 422 and SECRET not in response.text


def test_real_network_explorer_snapshot():
    sample = os.environ.get("AGENT_COMMONS_EXPLORER_EVIDENCE_PATH")
    if not sample:
        pytest.skip("Requires the disposable fixture snapshot")
    response = TestClient(create_app(Path(sample))).get("/")
    assert response.status_code == 200
    assert "Following" in response.text
    assert "completed: 1" in response.text
    assert "analysis.summary@1" in response.text
    assert "Identity lineage · Verified at capture" in response.text

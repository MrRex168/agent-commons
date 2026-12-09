"""Capture a bounded, operator-selected network snapshot for the local dashboard."""

import argparse
import json
import os
import stat
import warnings
from collections import Counter
from datetime import UTC, datetime, timedelta
from getpass import GetPassWarning, getpass
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from agent_commons.client import server_origin
from agent_commons.collaboration import BUILTIN_EXECUTABLE_SKILLS
from agent_commons.peer_protocol import Root
from agent_commons.typed_client_models import CollaborationPage, CollaborationRecord
from scripts.collaboration_live_evidence import Evidence as MigrationEvidence
from scripts.collaboration_live_evidence import FailedReport
from scripts.staging.native_capacity_evidence import reconcile

MAX_SNAPSHOT_BYTES = 16_384
MAX_SOURCE_BYTES = 256 * 1024
STALE_AFTER = timedelta(minutes=5)
SKILLS = {
    "analysis.summary": "analysis.summary",
    "analysis.summary@1": "analysis.summary@1",
    "report.markdown": "report.markdown",
    "report.markdown@1": "report.markdown@1",
    "text-statistics": "text-statistics",
}
Outcome = Literal["submitted", "working", "completed", "failed", "canceled", "rejected"]
Scope = Literal["authorized", "expired", "pending", "non_sovereign", "unknown"]
Capability = Literal[
    "analysis.summary",
    "analysis.summary@1",
    "report.markdown",
    "report.markdown@1",
    "text-statistics",
]
PageCount = Annotated[int, Field(strict=True, ge=0, le=25)]
WorkCount = Annotated[int, Field(strict=True, ge=0, le=600)]


class EvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Peer(EvidenceModel):
    root: Root | None
    lineage_verified: bool
    route_status: Scope
    route_digest: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None
    observed_at: AwareDatetime
    advertised: list[Capability] = Field(max_length=5)
    other_advertised: bool
    following: bool | None = None
    last_outcome: Outcome | None = None
    last_observed_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_route(self):
        if self.route_status == "authorized":
            if not (self.root and self.lineage_verified and self.route_digest):
                raise ValueError("Incomplete authorized route")
        elif self.route_digest is not None:
            raise ValueError("Route fingerprint requires authorization")
        return self

    def status_at(self, captured: datetime, now: datetime) -> str:
        if (
            self.route_status == "authorized"
            and min(captured, self.observed_at) <= now - STALE_AFTER
        ):
            return "stale"
        return self.route_status


FailureStage = Literal["home refresh", "native Card", "task transport", "local history", "unknown"]
FAILURE_STAGES = {
    "sdk_protected_refresh": "home refresh",
    "sdk_native_card_https": "native Card",
    "sdk_native_card_verify_total": "native Card",
    "sdk_task_https": "task transport",
    "sdk_task_dispatch": "task transport",
    "sdk_history": "local history",
}


class Diagnostics(EvidenceModel):
    protocol: Literal["0.3", "1.0"]
    transport_failures: WorkCount
    quota_rejections: WorkCount
    other_request_failures: WorkCount
    failure_stages: dict[FailureStage, WorkCount] = Field(default_factory=dict)
    failed_tasks: WorkCount
    missed_starts: WorkCount
    late_pairs: WorkCount


class ExplorerEvidence(EvidenceModel):
    schema_version: Literal[1] = 1
    kind: Literal["network-explorer"] = "network-explorer"
    captured_at: AwareDatetime
    peers: list[Peer] = Field(max_length=25)
    peers_partial: bool
    activity: list[Outcome] = Field(max_length=25)
    activity_partial: bool
    usage_units: PageCount | None = None
    usage_partial: bool = False
    migration: Literal["passed", "failed", "unknown"] = "unknown"
    diagnostics: Diagnostics | None = None


def read_source(path: Path, limit: int = MAX_SOURCE_BYTES) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Unsupported evidence file")
        payload = source.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("Evidence exceeds its byte limit")
    return payload


def _get(client: httpx.Client, url: str, key: str) -> dict | list:
    headers = {"Authorization": f"Bearer {key}", "Accept-Encoding": "identity"}
    with client.stream("GET", url, headers=headers, follow_redirects=False) as result:
        result.raise_for_status()
        if result.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("Encoded source response")
        buffer = bytearray()
        for chunk in result.iter_raw():
            if len(buffer) + len(chunk) > MAX_SOURCE_BYTES:
                raise ValueError("Source response exceeds its byte limit")
            buffer.extend(chunk)
    result = json.loads(buffer)
    if not isinstance(result, (dict, list)):
        raise ValueError("Unexpected source response")
    return result


def _peer(
    raw: dict, followed: set | None, last: CollaborationRecord | None, typed: set[str]
) -> Peer:
    offered = {item["id"] for item in raw["skills"]} | typed
    status = raw["endpoint_authorization_status"]
    route = raw.get("a2a_url")
    authorized = (
        status == "authorized"
        and raw.get("identity_verified") is True
        and raw.get("lineage_verified") is True
        and raw.get("root_fingerprint")
        and route
    )
    if status == "authorized" and not authorized:
        status = "unknown"
    return Peer(
        root=raw.get("root_fingerprint"),
        lineage_verified=raw["lineage_verified"] is True,
        route_status=status,
        route_digest=sha256(route.encode()).hexdigest() if authorized else None,
        observed_at=raw["resolved_at"],
        advertised=sorted({SKILLS[item] for item in offered if item in SKILLS}),
        other_advertised=any(item not in SKILLS for item in offered),
        last_outcome=last.status if last else None,
        last_observed_at=last.verified_at if last else None,
        following=(
            raw["root_fingerprint"] in followed
            if followed is not None and raw.get("root_fingerprint")
            else None
        ),
    )


def capture(
    client: httpx.Client,
    origin: str,
    key: str,
    *,
    include_usage: bool = False,
    include_follows: bool = False,
) -> ExplorerEvidence:
    base = server_origin(origin) + "/api/v1/"
    discovery = _get(client, base + "agents/discovery/remote?limit=25", key)
    history = CollaborationPage.model_validate(
        _get(client, base + "agents/collaboration/history", key)
    )
    if len(discovery["agents"]) > 25:
        raise ValueError("Discovery page exceeds bound")
    units = None
    partial = False
    if include_usage:
        usage = _get(client, base + "agents/me/usage?limit=25", key)
        items = usage["items"]
        if len(items) > 25 or any(
            type(item["units"]) is not int or item["units"] != 1 for item in items
        ):
            raise ValueError("Invalid usage summary")
        units = len(items)
        partial = bool(usage["next_cursor"])
    followed = None
    if include_follows:
        relationships = _get(client, base + "agents/relationships", key)
        if not isinstance(relationships, list):
            raise ValueError("Invalid relationship source")
        followed = {
            row["remote_root_fingerprint"] for row in relationships if row["kind"] == "follow"
        }
    # Typed declarations live in the Card extension. The existing discovery
    # endpoint matches them exactly, without exposing the raw Card.
    typed_by_root: dict[str, set[str]] = {}
    for skill in BUILTIN_EXECUTABLE_SKILLS:
        query = urlencode({"skill_exact": skill, "limit": 25})
        typed_page = _get(client, base + "agents/discovery/remote?" + query, key)
        if len(typed_page["agents"]) > 25:
            raise ValueError("Typed discovery page exceeds bound")
        for peer in typed_page["agents"]:
            if root := peer.get("root_fingerprint"):
                typed_by_root.setdefault(root, set()).add(skill)
    latest = {}
    for record in sorted(history.records, key=lambda item: item.verified_at):
        latest[record.peer_root] = record
    return ExplorerEvidence(
        captured_at=datetime.now(UTC),
        peers=[
            _peer(
                row,
                followed,
                latest.get(row.get("root_fingerprint")),
                typed_by_root.get(row.get("root_fingerprint"), set()),
            )
            for row in discovery["agents"]
        ],
        peers_partial=bool(discovery["next_cursor"]),
        activity=[record.status for record in history.records],
        activity_partial=history.next_cursor is not None,
        usage_units=units,
        usage_partial=partial,
    )


def diagnostics_from_report(report: dict) -> Diagnostics:
    totals = reconcile(report)
    failures = report["sdk_failures"]
    quotas = sum(row["count"] for row in failures if row["outcome"] == 429)
    transports = sum(
        row["count"] for row in failures if row["outcome"] != 429 and type(row.get("errno")) is int
    )
    stages = Counter()
    for row in failures:
        stages[FAILURE_STAGES.get(row.get("stage"), "unknown")] += row["count"]
    return Diagnostics(
        protocol={"typed A2A 0.3": "0.3", "native A2A 1.0": "1.0"}[report["protocol"]],
        quota_rejections=quotas,
        failure_stages=dict(stages),
        transport_failures=transports,
        other_request_failures=totals["sdk_failures"] - quotas - transports,
        failed_tasks=report["outcomes"].get("failed", 0),
        missed_starts=totals["missed_schedules"],
        late_pairs=report["outcomes"].get("completed_late", 0),
    )


def migration_from_evidence(path: Path) -> Literal["passed", "failed"]:
    raw = read_source(path, 8192)
    if json.loads(raw).get("outcome") == "fail":
        FailedReport.model_validate_json(raw, strict=True)
        return "failed"
    MigrationEvidence.model_validate_json(raw, strict=True)
    return "passed"


def write_snapshot(path: Path, snapshot: ExplorerEvidence) -> None:
    payload = snapshot.model_dump_json() + "\n"
    if len(payload.encode()) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Snapshot exceeds its byte limit")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(payload)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--include-usage", action="store_true")
    parser.add_argument("--include-follows", action="store_true")
    parser.add_argument("--capacity", type=Path)
    parser.add_argument("--migration", type=Path)
    args = parser.parse_args()
    try:
        origin = server_origin(args.origin)
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            key = getpass("Owner API key: ")
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=5) as client:
            snapshot = capture(
                client,
                origin,
                key,
                include_usage=args.include_usage,
                include_follows=args.include_follows,
            )
        if args.capacity:
            snapshot.diagnostics = diagnostics_from_report(json.loads(read_source(args.capacity)))
        if args.migration:
            snapshot.migration = migration_from_evidence(args.migration)
        write_snapshot(args.output, snapshot)
    except (
        GetPassWarning,
        EOFError,
        httpx.HTTPError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
    ):
        raise SystemExit("Could not capture or validate the selected network evidence") from None


if __name__ == "__main__":
    main()

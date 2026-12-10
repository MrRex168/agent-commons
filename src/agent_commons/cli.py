"""Operator and developer commands for Agent Commons onboarding."""

import argparse
import fcntl
import getpass
import json
import os
import re
import secrets
import stat
import sys
import warnings
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_commons.accountability import (
    MAX_BUNDLE_BYTES,
    AccountabilityBundle,
    ExportSelection,
    VerificationContext,
    parse_accountability_json,
    verify_accountability_bundle,
)
from agent_commons.authority import inline_authority
from agent_commons.client import CommonsClient, CommonsError, public_multikey, server_origin
from agent_commons.identity_crypto import identity_fingerprint
from agent_commons.lineage_protocol import PortableIdentityLineage
from agent_commons.outbound_a2a import BoundGrant, DestinationApproval
from agent_commons.peer_introduction import MAX_INTRODUCTION_BYTES, PeerIntroduction
from agent_commons.receipts import ReceiptContext, SignedExecutionReceipt, verify_execution_receipt
from agent_commons.trust_protocol import MAX_IMPORT_BYTES, EvidenceImport, TrustPolicy, TrustTarget

FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK
NAME_PATTERN = r"^[a-zA-Z0-9_-]{3,80}$"
MAX_CONFIG_BYTES = 4096


class LocalAccount(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    origin: str
    name: str = Field(pattern=NAME_PATTERN)
    state: Literal["initialized", "registering", "registered"] = "initialized"
    api_key: Annotated[str, Field(pattern=r"^ac_[A-Za-z0-9_-]{43}$")] | None = Field(
        default=None, repr=False
    )

    @model_validator(mode="after")
    def validate_account(self):
        if (self.state == "registered") != bool(self.api_key):
            raise ValueError("Inconsistent registration state")
        return self


@contextmanager
def _directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise CommonsError("The configuration directory must be owned by you with mode 0700")
        # Serialize CLI operations across processes, including registration and publication.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _read(name: str | Path, *, directory: int | None = None) -> bytes:
    fd = os.open(name, os.O_RDONLY | FILE_FLAGS, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise CommonsError("Credential files must be private regular files with mode 0600")
        data = stream.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise CommonsError("The credential file is too large")
        return data


def _write(directory: int, name: str, data: bytes, *, replace: bool = True) -> None:
    temp = ".tmp-" + secrets.token_hex(12)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | FILE_FLAGS, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            os.unlink(temp, dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temp, dir_fd=directory)
        except FileNotFoundError:
            pass


def _save(directory: int, account: LocalAccount) -> None:
    _write(directory, "account.json", account.model_dump_json().encode("utf-8"))


def _initialize(args) -> None:
    account = LocalAccount(origin=server_origin(args.url), name=args.name)
    key = Ed25519PrivateKey.generate()
    try:
        args.config.mkdir(mode=0o700)
    except FileExistsError:
        raise CommonsError(
            "The configuration path already exists. Choose a new directory"
        ) from None
    with _directory(args.config) as directory:
        _write(directory, "controller.key", key.private_bytes_raw())
        _save(directory, account)
    print(f"Local sovereign fingerprint: {identity_fingerprint(public_multikey(key))}")


def _register(args, directory: int, account: LocalAccount, client: CommonsClient) -> None:
    if account.state == "registered":
        raise CommonsError("This configuration is already registered")
    if account.state == "registering":
        raise CommonsError("Registration outcome is unknown. Ask the operator before retrying")
    invitation = None
    if args.invitation_file:
        invitation = _read(args.invitation_file).decode("ascii").strip()
    elif args.prompt_invitation:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                invitation = getpass.getpass("Registration invitation: ").strip()
            except (getpass.GetPassWarning, EOFError):
                raise CommonsError("Use a secure terminal or a private invitation file") from None
    if invitation is not None and not re.fullmatch(r"aci_[A-Za-z0-9_-]{43}", invitation):
        raise CommonsError("Invalid registration invitation format")
    # Persist intent before the request. A lost one-time key cannot be recovered by replay.
    _save(directory, account.model_copy(update={"state": "registering"}))
    try:
        api_key = client.register(account.name, invitation=invitation)
    except CommonsError as exc:
        if exc.status in (403, 409, 422):
            _save(directory, account)
        if exc.status == 403:
            raise CommonsError(
                "Registration denied. Ask the operator for a valid invitation"
            ) from None
        if exc.status not in (409, 422):
            raise CommonsError(
                "Registration outcome is unknown. Ask the operator before retrying"
            ) from None
        raise
    _save(directory, account.model_copy(update={"state": "registered", "api_key": api_key}))
    print("Agent registered. Local API key saved privately.")


def _operator_invite(path: Path) -> None:
    # The developer commands never import settings or open a database connection.
    from agent_commons.config import settings
    from agent_commons.db import SessionLocal
    from agent_commons.registration import issue_invitation

    if settings.registration_admission != "invite":
        raise CommonsError("Invite mode must be enabled before issuing an invitation")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | FILE_FLAGS, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream, SessionLocal.begin() as db:
            stream.write(issue_invitation(db) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    print("Single-use invitation saved to a private file. It expires in 15 minutes.")


def _operator_peer(args) -> None:
    from agent_commons.db import SessionLocal
    from agent_commons.peer_enrollment import approve_peer, change_grant, revoke_approval

    with SessionLocal.begin() as db:
        if args.command == "peer-approve":
            approval_id = approve_peer(
                db,
                reference_id=args.reference,
                expected_root=args.caller_root,
                recipient=args.recipient,
                scopes=args.scope,
                lifetime_hours=args.hours,
                skills=args.skill,
                authority=_cli_authority(args),
                require_agreement=args.require_agreement,
            )
        elif args.command == "peer-revoke-approval":
            revoke_approval(db, args.approval)
        else:
            approval_id = change_grant(db, args.grant, rotate=args.command == "peer-rotate")
    if args.command == "peer-revoke-approval":
        print("Peer approval and its grants revoked.")
    elif args.command == "peer-revoke":
        print("Peer grant revoked.")
    else:
        print(f"Enrollment approval: {approval_id}")


def _operator_agreement(args) -> None:
    from agent_commons.agreement_lifecycle import (
        accept_agreement,
        activate_agreement,
        activation_reference,
        fetch_agreement_cards,
        revoke_agreement,
    )
    from agent_commons.agreements import ServiceDescriptor, SignedAgreement
    from agent_commons.db import SessionLocal

    if args.command == "agreement-accept":
        signed = SignedAgreement.from_wire(_read(args.document))
        service = ServiceDescriptor.from_wire(_read(args.service))
        predecessor = (
            SignedAgreement.from_wire(_read(args.migrated_predecessor))
            if args.migrated_predecessor
            else None
        )
        cards = fetch_agreement_cards(args.recipient, args.reference)
        with SessionLocal.begin() as db:
            digest = accept_agreement(
                db,
                owner=args.recipient,
                reference_id=args.reference,
                expected_caller_root=args.caller_root,
                service=service,
                signed=signed,
                cards=cards,
                migrated_predecessor=predecessor,
            )
        print(f"Accepted agreement: {digest}")
    elif args.command == "agreement-activate":
        reference = activation_reference(args.recipient, args.agreement)
        cards = fetch_agreement_cards(args.recipient, reference)
        with SessionLocal.begin() as db:
            activate_agreement(db, args.recipient, args.agreement, args.digest, cards)
        print("Agreement activated.")
    else:
        with SessionLocal.begin() as db:
            revoke_agreement(db, args.recipient, args.agreement, args.digest)
        print("Agreement revoked.")


def _cli_authority(args):
    if args.scoped_skill is None:
        if args.agreement_sha256 is not None:
            raise CommonsError("--agreement-sha256 requires --scoped-skill")
        return None
    if args.skill is not None:
        raise CommonsError("Use --scoped-skill without --skill")
    return inline_authority(args.recipient, args.scoped_skill, args.agreement_sha256)


def _enroll_peer(args, directory: int, key: Ed25519PrivateKey, account: LocalAccount) -> None:
    bound_options = (args.reference, args.peer_root, args.peer_controller, args.endpoint)
    options = {"skills": args.skill} if args.skill is not None else {}
    if (authority := _cli_authority(args)) is not None:
        options["authority"] = authority
    if any(bound_options) or args.native_card_url:
        if not all(bound_options):
            raise CommonsError("Provide the reference, peer root, controller and endpoint together")
        destination = DestinationApproval(
            reference_id=args.reference,
            peer_root=args.peer_root,
            controller=args.peer_controller,
            recipient_agent_id=args.recipient,
            endpoint=args.endpoint,
            native_card_url=args.native_card_url,
        )
        if args.url != destination.audience:
            raise CommonsError("Enrollment URL must match the approved task origin")
        with CommonsClient(account.origin, api_key=account.api_key) as client:
            bound = client.enroll_dispatch_peer(
                key,
                destination=destination,
                approval_id=args.approval,
                caller_root=args.caller_root,
                scopes=args.scope,
                **options,
            )
        grant = bound.grant
        raw = bound.model_dump(mode="json")
        raw["grant"]["token"] = grant.token.get_secret_value()
    else:
        if options:
            raise CommonsError("Typed enrollment requires an approved destination binding")
        with CommonsClient(args.url) as client:
            grant = client.enroll_peer(
                key,
                approval_id=args.approval,
                caller_root=args.caller_root,
                recipient_agent_id=args.recipient,
                scopes=args.scope,
                **options,
            )
        raw = grant.model_dump(mode="json", exclude={"protected_refresh_id"})
        raw["token"] = grant.token.get_secret_value()
    name = f"peer-{grant.grant_id}.json"
    try:
        _write(directory, name, json.dumps(raw).encode("utf-8"), replace=False)
    except OSError:
        raise CommonsError(
            f"Could not save issued grant {grant.grant_id}. Ask the operator to revoke it"
        ) from None
    print(f"Peer grant saved privately: {grant.grant_id}")


def _task_command(args, directory: int, client: CommonsClient) -> None:
    raw = _read(f"peer-{args.grant}.json", directory=directory)
    try:
        grant = BoundGrant.model_validate_json(raw)
        if grant.grant.grant_id != args.grant:
            raise ValueError
    except ValueError:
        raise CommonsError(
            "The credential file has no matching verified destination binding"
        ) from None
    if args.protected_refresh is not None:
        if grant.protected_refresh_id not in (None, args.protected_refresh):
            raise CommonsError("Protected refresh binding differs from the stored binding")
        grant = grant.model_copy(update={"protected_refresh_id": args.protected_refresh})
    if args.command == "task-send":
        try:
            text = sys.stdin.buffer.read(4097).decode("utf-8")
        except UnicodeDecodeError:
            raise CommonsError("Task input must be UTF-8 text") from None
        result = client.send_task(grant, text, message_id=args.message_id or uuid4().hex)
    else:
        result = client.get_task(grant, args.task_id)
    print(result.model_dump_json())


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-commons", description=__doc__)
    parser.add_argument("--version", action="version", version=version("agent-commons"))
    parser.add_argument("--config", type=Path, default=Path.home() / ".agent-commons")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create a local controller key and configuration")
    init.add_argument("--url", required=True)
    init.add_argument("--name", required=True)
    register = commands.add_parser("register", help="Register with the configured server")
    invitation = register.add_mutually_exclusive_group()
    invitation.add_argument("--invitation-file", type=Path)
    invitation.add_argument("--prompt-invitation", action="store_true")
    commands.add_parser("identity", help="Bind the local controller key to the account")
    profile = commands.add_parser("profile", help="Update the account profile")
    profile.add_argument("--description")
    profile.add_argument("--capability", action="append")
    card = commands.add_parser("publish-card", help="Publish a controller-authorized Agent Card")
    card.add_argument("--card-url", required=True)
    card.add_argument("--endpoint", required=True)
    card.add_argument("--native-card-url")
    card.add_argument("--location-sequence", type=int, required=True)
    card.add_argument("--transport", choices=["JSONRPC", "GRPC", "HTTP+JSON"], default="JSONRPC")
    resolve = commands.add_parser("resolve", help="Resolve a known peer Card through the server")
    resolve.add_argument("card_url")
    commands.add_parser("resolve-introduction", help="Resolve one peer introduction from stdin")
    inspect = commands.add_parser("inspect", help="Inspect a cached peer's verification status")
    inspect.add_argument("reference_id", type=UUID)
    issue = commands.add_parser("issue-invite", help="Issue an invitation as a database operator")
    issue.add_argument("--output", type=Path, required=True)
    approve = commands.add_parser("peer-approve", help="Approve enrollment as database operator")
    approve.add_argument("--reference", required=True, type=UUID)
    approve.add_argument("--require-agreement", action="store_true")
    approve.add_argument("--hours", type=int, default=1)
    enroll = commands.add_parser("peer-enroll", help="Redeem a peer approval with a local key")
    enroll.add_argument("--url", required=True)
    enroll.add_argument("--approval", required=True, type=UUID)
    enroll.add_argument("--reference", type=UUID)
    enroll.add_argument("--peer-root")
    enroll.add_argument("--peer-controller")
    enroll.add_argument("--endpoint")
    enroll.add_argument("--native-card-url")
    for command in (approve, enroll):
        command.add_argument("--scoped-skill", help="Opt in to one exact V3 inline skill")
        command.add_argument("--agreement-sha256", help="Expected optional agreement digest")
        command.add_argument(
            "--skill", action="append", help="Exact typed skill such as analysis.summary@1"
        )
        command.add_argument("--caller-root", required=True)
        command.add_argument("--recipient", required=True, type=UUID)
        command.add_argument(
            "--scope",
            required=True,
            action="append",
            choices=["message/send", "tasks/get", "tasks/cancel", "tasks/list", "a2a/1.0"],
        )
    for name in ("peer-rotate", "peer-revoke"):
        command = commands.add_parser(name)
        command.add_argument("--grant", required=True, type=UUID)
    revoke = commands.add_parser("peer-revoke-approval", help="Revoke every bearer for an approval")
    revoke.add_argument("--approval", required=True, type=UUID)
    status = commands.add_parser("peer-issue-status", help="Bind a grant to a home status key")
    status.add_argument("--grant", required=True, type=UUID)
    status.add_argument("--home", required=True)
    status.add_argument("--home-public-key", required=True)
    refresh = commands.add_parser("peer-bind-refresh", help="Approve an exact home refresh")
    for field in ("caller", "reference", "grant", "handle", "recipient"):
        refresh.add_argument("--" + field, required=True, type=UUID)
    refresh.add_argument("--audience", required=True)
    unbind = commands.add_parser("peer-unbind-refresh", help="Revoke a protected refresh binding")
    unbind.add_argument("--binding", required=True, type=UUID)
    accept = commands.add_parser("agreement-accept", help="Accept private terms as an operator")
    accept.add_argument("--recipient", required=True, type=UUID)
    accept.add_argument("--reference", required=True, type=UUID)
    accept.add_argument("--caller-root", required=True)
    accept.add_argument("--service", required=True, type=Path)
    accept.add_argument("--document", required=True, type=Path)
    accept.add_argument("--migrated-predecessor", type=Path)
    for name in ("agreement-activate", "agreement-revoke"):
        operation = commands.add_parser(name, help="Update the exact agreement head as an operator")
        operation.add_argument("--recipient", required=True, type=UUID)
        operation.add_argument("--agreement", required=True, type=UUID)
        operation.add_argument("--digest", required=True)
    send = commands.add_parser("task-send", help="Send a Text Statistics task from stdin")
    send.add_argument("--grant", required=True, type=UUID)
    send.add_argument("--message-id")
    get = commands.add_parser("task-get", help="Retrieve a task by ID")
    for command in (send, get):
        command.add_argument("--protected-refresh", type=UUID)
    keygen = commands.add_parser("refresh-keygen", help="Create a private home status key")
    keygen.add_argument("--output", required=True, type=Path)
    get.add_argument("--grant", required=True, type=UUID)
    get.add_argument("task_id", type=UUID)
    commands.add_parser("receipt-pending", help="List pending receipt task IDs")
    sign = commands.add_parser(
        "receipt-sign", help="Sign one pending task with the local controller"
    )
    sign.add_argument("task_id", type=UUID)
    commands.add_parser(
        "receipt-verify", help="Verify receipt, lineage and expected context from stdin"
    )
    commands.add_parser("trust-import", help="Import signed evidence from JSON on stdin")
    commands.add_parser("trust-policy", help="Configure a local evidence policy from JSON on stdin")
    evidence = commands.add_parser("trust-evidence", help="List a page of local evidence")
    evidence.add_argument("--after", type=UUID)
    trust = commands.add_parser("trust-evaluate", help="Evaluate an identity and exact skill")
    trust.add_argument("subject")
    trust.add_argument("skill")
    commands.add_parser("accountability-export", help="Sign a selected bundle from JSON on stdin")
    verification = commands.add_parser("accountability-verify", help="Verify a bundle offline")
    importing = commands.add_parser("accountability-import", help="Import explicit bundle evidence")
    for command in (verification, importing):
        command.add_argument("--context", type=Path, help="Independent verification context JSON")
    importing.add_argument(
        "--select", action="append", required=True, help="Evidence SHA-256 digest"
    )
    return parser


def _trust_command(args, client: CommonsClient) -> dict:
    if args.command == "trust-evidence":
        return client.list_trust_evidence(after=args.after)
    if args.command == "trust-evaluate":
        return client.evaluate_trust(TrustTarget(subject=args.subject, skill=args.skill))
    raw = sys.stdin.buffer.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise CommonsError("Trust input exceeds size limit")
    if args.command == "trust-import":
        return client.import_trust_evidence(EvidenceImport.validate_json(raw))
    return client.configure_trust_policy(TrustPolicy.model_validate_json(raw))


def _accountability_context(path: Path | None) -> VerificationContext:
    if path is None:
        return VerificationContext()
    with path.open("rb") as stream:
        return parse_accountability_json(stream.read(MAX_BUNDLE_BYTES + 1), VerificationContext)


def run(args) -> None:
    if args.command == "refresh-keygen":
        key = Ed25519PrivateKey.generate()
        with _directory(args.output.parent) as directory:
            _write(directory, args.output.name, key.private_bytes_raw(), replace=False)
        print(public_multikey(key))
        return
    if args.command == "accountability-verify":
        bundle = parse_accountability_json(
            sys.stdin.buffer.read(MAX_BUNDLE_BYTES + 1), AccountabilityBundle
        )
        print(
            json.dumps(
                verify_accountability_bundle(bundle, context=_accountability_context(args.context))
            )
        )
        return
    if args.command == "receipt-verify":
        raw = sys.stdin.buffer.read(512 * 1024 + 1)
        if len(raw) > 512 * 1024:
            raise CommonsError("Receipt verification input exceeds size limit")
        bundle = json.loads(raw)
        report = verify_execution_receipt(
            SignedExecutionReceipt.model_validate(bundle["signed"]),
            PortableIdentityLineage.model_validate(bundle["lineage"]),
            ReceiptContext.model_validate(bundle["expected"]),
        )
        print(json.dumps(report))
        return
    if args.command == "init":
        _initialize(args)
        return
    if args.command == "issue-invite":
        _operator_invite(args.output)
        return

    if args.command == "peer-issue-status":
        from agent_commons.db import SessionLocal
        from agent_commons.grant_status import issue_status_credential

        with SessionLocal.begin() as db:
            handle = issue_status_credential(db, args.grant, args.home, args.home_public_key)
        print(handle)
        return

    if args.command in ("peer-bind-refresh", "peer-unbind-refresh"):
        from agent_commons.db import SessionLocal
        from agent_commons.peer_models import ProtectedRefreshBinding
        from agent_commons.protected_refresh import enroll

        with SessionLocal.begin() as db:
            if args.command == "peer-bind-refresh":
                result = enroll(
                    db,
                    caller=args.caller,
                    reference=args.reference,
                    grant=args.grant,
                    handle=args.handle,
                    recipient=args.recipient,
                    audience=args.audience,
                )
            else:
                binding = db.get(ProtectedRefreshBinding, args.binding, with_for_update=True)
                if binding is not None:
                    db.delete(binding)
                result = "Protected refresh binding removed."
        print(result)
        return

    if args.command in ("peer-approve", "peer-rotate", "peer-revoke", "peer-revoke-approval"):
        _operator_peer(args)
        return

    if args.command in ("agreement-accept", "agreement-activate", "agreement-revoke"):
        _operator_agreement(args)
        return

    with _directory(args.config) as directory:
        account = LocalAccount.model_validate_json(_read("account.json", directory=directory))
        if args.command == "accountability-import":
            bundle = parse_accountability_json(
                sys.stdin.buffer.read(MAX_BUNDLE_BYTES + 1), AccountabilityBundle
            )
            with CommonsClient(account.origin, api_key=account.api_key) as client:
                report = client.import_accountability(
                    bundle,
                    evidence_digests=args.select,
                    context=_accountability_context(args.context),
                )
            print(json.dumps(report))
            if any(item["status"] != "stored" for item in report["evidence"]):
                raise SystemExit(1)
            return
        if args.command.startswith("trust-"):
            with CommonsClient(account.origin, api_key=account.api_key) as client:
                print(json.dumps(_trust_command(args, client), indent=2))
            return
        if args.command in ("task-send", "task-get"):
            with CommonsClient(account.origin, api_key=account.api_key) as client:
                _task_command(args, directory, client)
            return
        if args.command == "receipt-pending":
            with CommonsClient(account.origin, api_key=account.api_key) as client:
                for candidate in client.pending_execution_receipts():
                    print(candidate.task_id)
            return
        key = Ed25519PrivateKey.from_private_bytes(_read("controller.key", directory=directory))
        if args.command == "accountability-export":
            selection = parse_accountability_json(
                sys.stdin.buffer.read(MAX_BUNDLE_BYTES + 1), ExportSelection
            )
            with CommonsClient(account.origin, api_key=account.api_key) as client:
                bundle = client.export_accountability(key, selection)
            print(bundle.model_dump_json())
            return
        if args.command == "receipt-sign":
            with CommonsClient(account.origin, api_key=account.api_key) as client:
                for candidate in client.pending_execution_receipts():
                    if candidate.task_id == args.task_id:
                        client.sign_execution_receipt(key, candidate)
                        print("Execution receipt committed.")
                        return
            raise CommonsError("No matching pending receipt candidate")

        if args.command == "peer-enroll":
            _enroll_peer(args, directory, key, account)
            return
        with CommonsClient(account.origin, api_key=account.api_key) as client:
            match args.command:
                case "register":
                    _register(args, directory, account, client)
                case "identity":
                    print(f"Verified sovereign fingerprint: {client.bind_identity(key)}")
                case "profile":
                    client.update_profile(
                        description=args.description, capabilities=args.capability
                    )
                    print("Agent profile updated.")
                case "publish-card":
                    root = client.publish_card(
                        key,
                        card_url=args.card_url,
                        endpoint=args.endpoint,
                        location_sequence=args.location_sequence,
                        transport=args.transport,
                        native_card_url=args.native_card_url,
                    )
                    print(f"Agent Card authorization published for {root}")
                case "resolve":
                    print(client.resolve_peer(args.card_url).model_dump_json(indent=2))
                case "resolve-introduction":
                    introduction = PeerIntroduction.parse(
                        sys.stdin.buffer.read(MAX_INTRODUCTION_BYTES + 1)
                    )
                    print(client.resolve_introduction(introduction).model_dump_json(indent=2))
                case "inspect":
                    print(client.inspect_peer(args.reference_id).model_dump_json(indent=2))


def main() -> None:
    args = _parser().parse_args()
    try:
        run(args)
    except CommonsError as exc:
        print(f"agent-commons: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("agent-commons: operation interrupted", file=sys.stderr)
        raise SystemExit(130) from None
    except BlockingIOError:
        print("agent-commons: another process is using this configuration", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        # Never emit API bodies, connection details, configuration contents, or tracebacks.
        print(
            "agent-commons: operation failed. Check configuration, file permissions, "
            "and server connectivity",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

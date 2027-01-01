"""Reconcile a single Lua CreateEmptyTimeline error without native calls."""

from __future__ import annotations

import hashlib
import os
import re
import zipfile
from pathlib import Path
from typing import Any

from agent.client import BridgeProtocolError
from providers.resolve.lua_editing import WriteReceipt, atomic_json, bounded_text
from providers.resolve.lua_transport import LuaSnapshotClient, read_project_snapshot
from providers.resolve.marker_supervisor import _json
from providers.resolve.marker_transport import MarkerSlot

ERROR = "VERIFY_FAILED"
KIND = "create_timeline_verify_failed_v1"


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise BridgeProtocolError(reason)


def _local(path: Path) -> Path:
    _require(
        not path.is_symlink() and path.resolve() == path, "Linked recovery evidence."
    )
    return path


def _snapshot(path: Path) -> tuple[dict[str, str], str]:
    _require(_local(path).is_file(), "Missing timeline backup or error response.")
    project = read_project_snapshot(path)
    with zipfile.ZipFile(path) as archive:
        _require(
            archive.namelist().count("project.xml") == 1, "Ambiguous DRP identity."
        )
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return project, digest.hexdigest()


def _packet(
    client: LuaSnapshotClient, identity: str, project: str, name: str
) -> MarkerSlot | None:
    root = client.root
    if client.transport == "lua":
        # The file bridge resets request.lua in its finally block. Never run it.
        mailbox = _local(root / "request.lua")
        _require(
            mailbox.stat().st_size <= 128
            and mailbox.read_bytes().strip() == b"return nil",
            "Lua mailbox is not idle.",
        )
        return None
    archive = _local(root / ("retired-timeline-" + identity))
    live = _local(root / "inbox").exists()
    archived = _local(archive / "inbox").exists()
    _require(live != archived, "Missing or conflicting timeline packet.")
    slot = MarkerSlot.existing(
        root if live else archive, client.session, identity, client.max_payload_bytes
    )
    _require(
        slot.request
        == dict(
            session=client.session,
            id=identity,
            action="create_timeline",
            expires=slot.request["expires"],
            confirm=True,
            project_id=project,
            arguments={"name": name},
        ),
        "Pending packet differs from the original timeline request.",
    )
    return slot


def recover_timeline(
    client: LuaSnapshotClient,
    *,
    expected_project_id: str,
    name: str,
    idempotency_key: str,
    mode: str,
    confirm: bool = False,
) -> dict[str, Any]:
    """Retire only a proven terminal error. A DRP header cannot prove creation."""
    _require(mode in ("inspect", "reconcile"), "Unknown timeline recovery mode.")
    _require(
        mode != "reconcile" or confirm is True, "Reconciliation needs confirm=true."
    )
    project = bounded_text(expected_project_id, "Expected project ID")
    name = bounded_text(name, "Timeline name")
    root = client.root
    lock = root / "client.lock"
    with lock.open("x", encoding="ascii") as stream:
        stream.write(str(os.getpid()))
    try:
        metadata = _json(_local(root / "session.json"))
        _require(
            metadata.get("session") == client.session
            and metadata.get("transport", "lua") == client.transport,
            "Timeline session changed.",
        )
        _require(_local(root / "receipts").is_dir(), "Original receipt is missing.")
        receipt = WriteReceipt(
            root, idempotency_key, "create_timeline", project, {"name": name}
        )
        saved = _json(_local(receipt.path))
        identity = saved.get("command_id")
        _require(
            isinstance(identity, str)
            and bool(re.fullmatch("[0-9a-f]{32}", identity))
            and saved.get("fingerprint") == receipt.fingerprint,
            "Original command, project, name or key mismatch.",
        )
        assert isinstance(identity, str)
        pending = dict(
            command_id=identity, fingerprint=receipt.fingerprint, status="pending"
        )
        result = dict(
            command_id=identity,
            session=client.session,
            project_id=project,
            name=name,
            native_error=ERROR,
            creation_verified=False,
            retryable=False,
            native_write_requested=False,
        )
        if saved.get("status") == "rejected":
            evidence = saved.get("recovery")
            _require(
                saved.get("error") == ERROR
                and isinstance(evidence, dict)
                and evidence.get("kind") == KIND
                and evidence.get("session") == client.session,
                "Not a reconciled timeline verification failure.",
            )
            return {**result, "reconciled": True, "historical": True}
        _require(
            saved == pending,
            "Only the exact pending timeline receipt can be reconciled.",
        )
        slot = _packet(client, identity, project, name)
        backup = root / f"{identity}.before.drp"
        response = root / f"{identity}.error_{ERROR}.drp"
        _require(
            set(root.glob(f"{identity}*.drp")) == {backup, response},
            "Missing or conflicting timeline acknowledgement.",
        )
        before, backup_hash = _snapshot(backup)
        after, error_hash = _snapshot(response)
        _require(
            before == after and before["id"] == project,
            "Timeline project identity mismatch.",
        )
        evidence = dict(
            kind=KIND,
            session=client.session,
            backup_path=str(backup),
            response_path=str(response),
            backup_sha256=backup_hash,
            response_sha256=error_hash,
        )
        if mode == "reconcile":
            _require(
                _json(receipt.path) == pending
                and set(root.glob(f"{identity}*.drp")) == {backup, response},
                "Timeline evidence changed during reconciliation.",
            )
            _local(receipt.path.with_suffix(".tmp"))
            # Reading the exports may take time. Revalidate the exact mailbox
            # under client.lock before moving anything, including on resume.
            checked = _packet(client, identity, project, name)
            if slot is not None:
                _require(
                    checked is not None
                    and checked.path == slot.path
                    and checked.packet == slot.packet,
                    "Timeline packet changed during recovery.",
                )
            if slot is not None and slot.root == root:
                # The pending receipt still fences writes if interrupted after rename.
                archive = _local(root / ("retired-timeline-" + identity))
                archive.mkdir(exist_ok=True)
                slot.path.rename(archive / "inbox")
            atomic_json(
                receipt.path,
                {**pending, "status": "rejected", "error": ERROR, "recovery": evidence},
            )
        return {
            **result,
            **evidence,
            "historical": False,
            "reconciled": mode == "reconcile",
        }
    finally:
        lock.unlink(missing_ok=True)

"""Issue 47: a verified native error is terminal, not a successful creation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from mcp import Client
from test_automatic_connection import profile_at
from test_lua_create_project_native import LuaError, NativeCreation
from test_lua_editing import serve
from test_marker_transport import dispatch_without_ack, slot_request, snapshot

from agent.client import BridgeProtocolError
from mcp_server.automatic import AutomaticServer
from mcp_server.managed_marker import claim_write_key
from providers.resolve import timeline_receipt
from providers.resolve.lua_cleanup import cleanup_responses
from providers.resolve.lua_editing import WriteReceipt, atomic_json
from providers.resolve.lua_transport import LuaSnapshotClient, prepare
from providers.resolve.marker_supervisor import Supervisor, SupervisorError
from providers.resolve.marker_transport import MarkerSlot, prepare_marker
from providers.resolve.timeline_receipt import recover_timeline

KEY = "original-key"
NAME = "Тест 4K"
PROJECT = "project-id"
ARGS: dict[str, Any] = dict(name=NAME, expected_project_id=PROJECT, idempotency_key=KEY)
CREATE: dict[str, Any] = dict(
    arguments={"name": NAME},
    expected_project_id=PROJECT,
    idempotency_key=KEY,
    confirm=True,
)


def fixture(root: Path, mp: pytest.MonkeyPatch) -> tuple[LuaSnapshotClient, str, Path]:
    prepare_marker(root)
    client = LuaSnapshotClient(root)
    dispatch_without_ack(client, mp, "create_timeline", **CREATE)
    identity = slot_request(root).identity
    snapshot(root / (identity + ".before.drp"))
    snapshot(root / (identity + ".error_VERIFY_FAILED.drp"))
    mp.setattr(MarkerSlot, "publish", lambda *a: pytest.fail("republication"))
    with pytest.raises(BridgeProtocolError, match="mode=inspect"):
        client.request("create_timeline", 3, **CREATE)
    receipt = next((root / "receipts").glob("*.json"))
    assert json.loads(receipt.read_bytes())["status"] == "pending"
    return client, identity, receipt


def test_managed_recovery_without_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = profile_at(tmp_path)
    root = profile.runtime_base / "original"
    client, identity, receipt = fixture(root, monkeypatch)
    active = dict(
        schema=1,
        phase="resolve_absent",
        session=client.session,
        runtime=str(root),
        generation=uuid4().hex,
        dispatch_started=True,
        process=dict(
            pid=123,
            creation_time="123456",
            executable_path="fixture",
            window_handle=123,
        ),
    )
    generations = profile.state_directory / "generations"
    generations.mkdir(parents=True, exist_ok=True)
    atomic_json(generations / (active["generation"] + ".json"), active)
    claim_write_key(profile, active, KEY)
    server = AutomaticServer(profile, start_worker=False)
    monkeypatch.setattr(
        server.connection, "ensure", lambda **kw: pytest.fail("bootstrap")
    )
    supervisor = Supervisor(profile, adapter=object())
    with pytest.raises(SupervisorError, match="PREVIOUS_RUNTIME_REQUIRES_RECOVERY"):
        supervisor._audit_rotation()
    before = receipt.read_bytes()
    evidence = {p: p.read_bytes() for p in root.glob("*.drp")}
    tool = "resolve_lua_create_timeline"

    async def check() -> None:
        async with Client(server) as mcp:
            inspect = await mcp.call_tool(tool, dict(**ARGS, mode="inspect"))
            assert not inspect.is_error, inspect.content
            assert inspect.structured_content["command_id"] == identity
            assert inspect.structured_content["reconciled"] is False
            assert receipt.read_bytes() == before and (root / "inbox").is_dir()
            wrong = await mcp.call_tool(
                tool,
                {
                    **ARGS,
                    "mode": "reconcile",
                    "confirm": True,
                    "idempotency_key": "other",
                },
            )
            assert wrong.is_error and receipt.read_bytes() == before
            assert (
                len(list((profile.state_directory / "write-owners").glob("*.json")))
                == 1
            )
            for replay in (False, True):
                response = await mcp.call_tool(
                    tool, dict(**ARGS, mode="reconcile", confirm=True)
                )
                assert not response.is_error, response.content
                data = response.structured_content
                assert data["reconciled"] and data["historical"] is replay
                assert (
                    not data["creation_verified"] and not data["native_write_requested"]
                )

    asyncio.run(check())
    assert root in supervisor._audit_rotation()
    assert not (root / "inbox").exists()
    assert (root / ("retired-timeline-" + identity) / "inbox/.owner.json").exists()
    assert json.loads(receipt.read_bytes())["error"] == "VERIFY_FAILED"
    assert all(p.read_bytes() == raw for p, raw in evidence.items())
    with pytest.raises(RuntimeError, match="Historical"):
        client.request("create_timeline", 3, **CREATE)
    other = WriteReceipt(root, "other", "create_timeline", PROJECT, {"name": "Another"})
    other.begin(uuid4().hex)
    other.reject("NAME_EXISTS")
    atomic_json(root / "stopped.json", {"session": client.session})
    cleanup_responses(root, confirm=True)
    assert all(p.read_bytes() == raw for p, raw in evidence.items())


@pytest.mark.parametrize(
    "bad",
    [
        "key",
        "name",
        "project",
        "backup",
        "response",
        "ambiguous",
        "missing",
        "owner",
        "confirm",
        "lock",
        "action",
        "packet",
        "unanswered",
        "session",
        "race",
    ],
)
def test_no_retirement_without_exact_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    root = tmp_path / "session"
    client, identity, receipt = fixture(root, monkeypatch)
    fields = dict(**ARGS, mode="reconcile", confirm=True)
    if bad == "key":
        fields["idempotency_key"] = "different"
    if bad == "name":
        fields["name"] = "different"
    if bad == "project":
        fields["expected_project_id"] = "different"
    if bad == "confirm":
        fields["confirm"] = False
    if bad == "backup":
        snapshot(root / (identity + ".before.drp"), "wrong")
    if bad == "response":
        snapshot(root / (identity + ".error_VERIFY_FAILED.drp"), "wrong")
    if bad == "ambiguous":
        snapshot(root / (identity + ".ok.drp"))
    if bad == "missing":
        (root / (identity + ".before.drp")).unlink()
    if bad == "owner":
        atomic_json(root / "inbox/.owner.json", {})
    if bad == "packet":
        (root / "inbox/ready.marker").unlink()
    if bad == "lock":
        (root / "client.lock").touch()
    if bad == "action":
        data = json.loads(receipt.read_bytes())
        data["fingerprint"] = WriteReceipt(
            root, KEY, "create_project", PROJECT, {"name": NAME}
        ).fingerprint
        atomic_json(receipt, data)
    if bad == "session":
        data = json.loads((root / "session.json").read_bytes())
        atomic_json(root / "session.json", {**data, "session": uuid4().hex})
    if bad == "unanswered":
        (root / (identity + ".error_VERIFY_FAILED.drp")).unlink()
    if bad == "race":
        snapshot_reader = timeline_receipt._snapshot

        def change(path: Path) -> Any:
            result = snapshot_reader(path)
            if path.name.endswith(".error_VERIFY_FAILED.drp"):
                (root / "inbox/ready.marker").unlink()
            return result

        monkeypatch.setattr(timeline_receipt, "_snapshot", change)
    old = receipt.read_bytes()
    with pytest.raises((RuntimeError, ValueError, OSError)):
        recover_timeline(client, **fields)
    assert old == receipt.read_bytes() and (root / "inbox").is_dir()


def test_resume_after_archival(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "original"
    client, identity, receipt = fixture(root, monkeypatch)

    def crash(*a: Any) -> None:
        raise OSError("crash")

    with monkeypatch.context() as mp:
        mp.setattr(timeline_receipt, "atomic_json", crash)
        with pytest.raises(OSError, match="crash"):
            recover_timeline(client, **ARGS, mode="reconcile", confirm=True)
    assert not (root / "inbox").exists()
    assert json.loads(receipt.read_bytes())["status"] == "pending"
    assert recover_timeline(client, **ARGS, mode="reconcile", confirm=True)[
        "reconciled"
    ]
    assert (root / ("retired-timeline-" + identity) / "inbox").is_dir()


def test_legacy_file_mailbox(tmp_path: Path) -> None:
    root = tmp_path / "legacy"
    prepare(root)
    client = LuaSnapshotClient(root)
    worker = serve(root, "error_VERIFY_FAILED")
    try:
        with pytest.raises(BridgeProtocolError, match="VERIFY_FAILED"):
            client.request(
                "create_timeline",
                3,
                **{**CREATE, "expected_project_id": "test-project"},
            )
    finally:
        worker.join(4)
    fields = {
        **ARGS,
        "expected_project_id": "test-project",
        "mode": "reconcile",
        "confirm": True,
    }
    (root / "request.lua").write_text("occupied")
    with pytest.raises(BridgeProtocolError, match="mailbox"):
        recover_timeline(client, **fields)
    (root / "request.lua").write_text("return nil\n")
    assert recover_timeline(client, **fields)["reconciled"]
    assert (root / "request.lua").read_text() == "return nil\n"


@pytest.mark.parametrize(
    "failure", ["lag", "wrong_id", "stale", "duplicate", "missing_id", "exception"]
)
def test_lua_retries_only_readback(failure: str) -> None:
    native = NativeCreation()
    native.lua.globals().mode = failure
    native.lua.execute("""
        writes=0; reads=0
        local created={GetUniqueId=function()
            if mode~='missing_id' then return 'new-id' end
        end,
            GetName=function()return 'Timeline' end}
        local pool={CreateEmptyTimeline=function() writes=writes+1;return created end}
        old.GetMediaPool=function()return pool end
        old.GetTimelineCount=function()
            if writes==0 then return 0 end
            reads=reads+1
            if mode=='stale' or (mode=='lag' and reads<3) then return 0 end
            return 1
        end
        old.GetTimelineByIndex=function()
            if mode=='wrong_id' then
                return {GetName=created.GetName,
                        GetUniqueId=function()return 'wrong' end}
            end
            if mode=='exception' then error('readback failed') end
            return created
        end
        if mode=='duplicate' then
            old.GetTimelineCount=function() return writes==0 and 1 or 2 end
            old.GetTimelineByIndex=function()
                if writes>0 then return created end
                return {GetName=function() return 'other' end}
            end
        end
    """)
    if failure == "lag":
        native.dispatch("Timeline", action="create_timeline")
        assert native.lua.globals().saves == 2
    else:
        with pytest.raises(LuaError, match="VERIFY_FAILED"):
            native.dispatch("Timeline", action="create_timeline")
        assert native.lua.globals().saves == 1
    assert native.lua.globals().writes == 1 and len(native.exports) == 1
    assert native.now < 101

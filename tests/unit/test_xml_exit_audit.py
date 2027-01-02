import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from test_xml_partial_recovery import fixture, recover

from bridges.resolve.ResolveBridge import BridgeOperationError
from providers.resolve import xml_exit_audit as audit
from providers.resolve import xml_partial_recovery as recovery


def seed_database(db: sqlite3.Connection) -> None:
    db.executescript("""
    CREATE TABLE SM_Project_Sm2Timeline (DbOwner,DbAssociate);
    CREATE TABLE Sm2Timeline (Sm2Timeline_id,Name,Sequence);
    CREATE TABLE Sm2Sequence (Sm2Sequence_id);
    CREATE TABLE Sm2TiTrack (Sm2TiTrack_id,Sequence,Type);
    CREATE TABLE Sm2TiItem_Sm2TiTrack (DbOwner, DbAssociate, DbIndex);
    CREATE TABLE Sm2TiItem (Sm2TiItem_id, DbType, Start, Duration, [In], MediaFilePath);
    INSERT INTO SM_Project_Sm2Timeline VALUES ('P','T');
    INSERT INTO Sm2Timeline VALUES ('T','Demo','S');
    INSERT INTO Sm2Sequence VALUES ('S');
    INSERT INTO Sm2TiTrack VALUES ('V','S',0),('A','S',1);
    INSERT INTO Sm2TiItem_Sm2TiTrack VALUES ('V','c',0);
    INSERT INTO Sm2TiItem VALUES ('c','Sm2TiVideoClip',216000,499,36,'intro.mp4');
    """)


@pytest.mark.parametrize(
    "change",
    ["clean", "duration", "fractional", "path", "missing", "extra", "other", "audio"],
)
def test_verify_saved_track(change: str) -> None:
    db = sqlite3.connect(":memory:")
    seed_database(db)
    params = (
        db,
        dict(project_id="P", timeline_id="T", plan={"name": "Demo"}),
        [["c", 216000, 499, 36, "intro.mp4"]],
    )
    if change == "clean":
        assert audit.saved_items(*params) == params[-1]
    else:
        db.execute(
            dict(
                duration="UPDATE Sm2TiItem SET Duration=500",
                fractional="UPDATE Sm2TiItem SET Duration=499.5",
                path="UPDATE Sm2TiItem SET MediaFilePath='other.mp4'",
                missing="DELETE FROM Sm2TiItem_Sm2TiTrack",
                extra="INSERT INTO Sm2TiItem_Sm2TiTrack VALUES ('V','d',1)",
                other="UPDATE SM_Project_Sm2Timeline SET DbOwner='Q'",
                audio="INSERT INTO Sm2TiItem_Sm2TiTrack VALUES ('A','e',0)",
            )[change]
        )
        with pytest.raises(BridgeOperationError):
            audit.saved_items(*params)
    db.close()


def test_reject_live_or_unknown_process(monkeypatch: pytest.MonkeyPatch) -> None:
    active: dict[str, Any] = {"process": {}}
    monkeypatch.setattr(audit, "read_active", lambda p: active)

    def deny(_: object) -> None:
        raise RuntimeError("still live")

    monkeypatch.setattr(audit, "_process_exit_proof", deny)
    with pytest.raises(RuntimeError, match="still live"):
        audit.verify_saved(Mock(), dict(active=active, exited=True))


def test_native_error_not_recoverable() -> None:
    with pytest.raises(BridgeOperationError):
        audit.native_items(
            [{"call": {}, "response": {"objects": {}, "error": "rejected"}}],
            {"plan": {}},
        )


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "wrong-source",
        "duplicate-getter",
        "wrong-request",
        "wrong-project",
        "wrong-timeline",
        "not-short",
        "partial-response",
        "duplicate-write",
        "wrong-selection",
        "other-pool",
        "failed-settings",
        "wrong-create",
    ],
)
def test_original_native_getters_must_prove_the_legacy_failure(fault: str) -> None:
    objects: dict[str, Any] = {}

    def obj(key: str, kind: str, **values: Any) -> None:
        args = {
            "GetClipProperty": ["File Path"],
            "GetStart": [False],
            "GetDuration": [False],
            "GetEnd": [False],
        }
        objects[key] = dict(
            kind=kind,
            cache=[
                dict(method=m, arguments={"a": args.get(m, [])}, result=value)
                for m, value in values.items()
            ],
        )

    obj("r", "Resolve", GetProjectManager={"r": "pm"})
    obj("pm", "ProjectManager", GetCurrentProject={"r": "p"})
    obj(
        "p",
        "Project",
        GetCurrentTimeline={"r": "t"},
        GetName="Demo",
        GetUniqueId="P",
        GetMediaPool={"r": "pool"},
    )
    obj("t", "Timeline", GetName="Edit", GetStartFrame=216000, GetUniqueId="T")
    obj(
        "clip",
        "TimelineItem",
        GetStart=216000,
        GetDuration=499,
        GetSourceStartFrame=36,
        GetSourceEndFrame=535,
        GetEnd=216499,
        GetTrackTypeAndIndex={"a": ["video", 1]},
        GetUniqueId="clip-id",
        GetMediaPoolItem={"r": "src"},
    )
    obj("src", "MediaPoolItem", GetClipProperty="intro.mp4")
    req = dict(
        mediaPoolItem={"r": "src"},
        startFrame=36,
        endFrame=535,
        recordFrame=216000,
        trackIndex=1,
        mediaType=1,
    )
    clip = dict(
        kind="video", track=1, start=0, duration=500, source_in=36, path="intro.mp4"
    )
    journal: dict[str, Any] = dict(
        project_id="P",
        timeline_id="T",
        plan=dict(name="Edit", start_frame=216000, clips=[clip]),
    )
    returned = [{"r": "clip"}]
    if fault == "wrong-source":
        clip["path"] = "other.mp4"
    elif fault == "duplicate-getter":
        objects["clip"]["cache"].append(objects["clip"]["cache"][0])
    elif fault == "wrong-request":
        req["recordFrame"] = 216001
    elif fault == "wrong-project":
        journal["project_id"] = "P2"
    elif fault == "wrong-timeline":
        journal["timeline_id"] = "T2"
    elif fault == "not-short":
        clip["duration"] = 499
    elif fault == "partial-response":
        returned.clear()
    trace = dict(
        response=dict(error=None, objects=objects, result={"a": returned}),
        call=dict(
            kind="call",
            method="AppendToTimeline",
            object="pool",
            arguments={"a": [{"a": [{"m": list(req.items())}]}]},
        ),
    )

    def change(
        method: str, target: str, result: Any = True, *args: Any
    ) -> dict[str, Any]:
        return dict(
            call=dict(
                kind="call", method=method, object=target, arguments={"a": list(args)}
            ),
            response=dict(result=result, error=None),
        )

    traces = [
        dict(call={"kind": "root"}, response={"error": None}),
        change("SaveProject", "pm"),
        change("ExportProject", "pm"),
        change(
            "ImportMedia",
            "other" if fault == "other-pool" else "pool",
            {"a": [{"r": "src"}]},
        ),
        change(
            "CreateEmptyTimeline",
            "pool",
            {"r": "t"},
            "Bad" if fault == "wrong-create" else "Edit",
        ),
        change("SetSettings", "t", fault != "failed-settings"),
        change("SetSettings", "t"),
        change("SetStartTimecode", "t"),
        change("AddTrack", "t"),
        change("DeleteTrack", "t"),
        change(
            "SetCurrentTimeline",
            "p",
            True,
            {"r": "other" if fault == "wrong-selection" else "t"},
        ),
        trace,
    ]
    if fault == "duplicate-write":
        traces.append(change("DeleteTrack", "t"))
    if fault == "none":
        assert audit.native_items(traces, journal) == (
            "Demo",
            [["clip-id", 216000, 499, 36, "intro.mp4"]],
        )
    else:
        with pytest.raises(BridgeOperationError):
            audit.native_items(traces, journal)


@pytest.mark.parametrize("changed", [False, True])
def test_offline_audit_rechecks_before_archival_and_never_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    worker, native, active, owner, journal, trace = fixture(tmp_path, monkeypatch)
    profile = worker.profile
    inbox = Path(active["runtime"]) / "inbox"
    original = {p: p.read_bytes() for p in (owner, journal, trace)}

    def contents(folder: Path) -> dict[Path, bytes]:
        return {
            p.relative_to(folder): p.read_bytes()
            for p in folder.rglob("*")
            if p.is_file()
        }

    packet = contents(inbox)
    assert packet
    with pytest.raises(BridgeOperationError, match="generation"):
        audit.audit(profile, "original-key", confirm=True)
    active["phase"] = "waiting_project"
    with pytest.raises(BridgeOperationError, match="generation"):
        recovery.proof(profile, "original-key")
    monkeypatch.setattr(
        "providers.resolve.render_process_recovery._process_exit_proof",
        lambda process: {"state": "original_pid_absent"},
    )
    result = dict(
        verification_scope=audit.SCOPE,
        native_verified=True,
        live_session_verified=False,
        native_writes_sent=0,
        automatic_resume_allowed=False,
        matches_plan=False,
    )
    verify = Mock(
        side_effect=[result, result, {**result, "changed": True} if changed else result]
    )
    monkeypatch.setattr(audit, "verify_saved", verify)
    assert audit.audit(profile, "original-key") == result
    assert recovery.terminal_failure(profile, owner) is None
    assert contents(inbox) == packet
    assert all(p.read_bytes() == data for p, data in original.items())
    if changed:
        with pytest.raises(BridgeOperationError, match="changed"):
            audit.audit(profile, "original-key", confirm=True)
        assert recovery.terminal_failure(profile, owner) is None
        assert contents(inbox) == packet
    else:
        assert audit.audit(profile, "original-key", confirm=True) == result
        terminal = recovery.terminal_failure(profile, owner)
        assert terminal is not None and terminal["state"] == "terminal_partial_failure"
        assert not inbox.exists()
        assert contents(Path(terminal["archive"])) == packet
        assert audit.audit(profile, "original-key", confirm=True) == result
    assert verify.call_count == 3
    assert all(p.read_bytes() == data for p, data in original.items())
    assert native.project.media_pool.append_calls == 1


def test_live_reconciliation_is_not_an_offline_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, *_ = fixture(tmp_path, monkeypatch)
    recover(worker, reconcile=True)
    with pytest.raises(BridgeOperationError, match="live recovery"):
        audit.audit(worker.profile, "original-key")


def test_private_snapshot_and_repeatable_exit_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "Demo" / "Project.db"
    source.parent.mkdir()
    db = sqlite3.connect(source)
    seed_database(db)
    db.close()
    original = source.read_bytes()
    identity = {"id": "P", "name": "Demo"}
    active = dict(
        process={"pid": 123}, runtime=str(tmp_path), last_native_project=identity
    )
    journal = dict(
        project_id="P",
        timeline_id="T",
        plan={"name": "Demo"},
        error={"code": "XML_APPEND_UNCERTAIN"},
    )
    bundle = dict(active=active, exited=True, journal=journal, evidence={})
    monkeypatch.setattr(audit, "read_active", lambda p: active)
    monkeypatch.setattr(
        audit,
        "_process_exit_proof",
        Mock(
            side_effect=[
                dict(state="original_pid_absent", enumerated_process_count=count)
                for count in (51, 52, 53)
            ]
        ),
    )
    monkeypatch.setattr(
        audit,
        "native_items",
        lambda traces, j: ("Demo", [["c", 216000, 499, 36, "intro.mp4"]]),
    )
    monkeypatch.setattr(
        audit,
        "inspect_project_library",
        lambda **kwargs: dict(
            project_database_paths=[str(source)], projects=[identity]
        ),
    )

    def inspect_copy(path: Path) -> dict[str, str]:
        assert path.parent != source.parent and path.read_bytes() == original
        return identity

    monkeypatch.setattr(audit, "_project", inspect_copy)
    first = audit.verify_saved(Mock(), bundle)
    assert first == audit.verify_saved(Mock(), bundle)
    assert first["live_session_verified"] is False and first["native_writes_sent"] == 0
    assert source.read_bytes() == original and list(source.parent.iterdir()) == [source]
    source.with_suffix(".db-wal").touch()
    with pytest.raises(RuntimeError, match="SIDECAR"):
        audit.verify_saved(Mock(), bundle)

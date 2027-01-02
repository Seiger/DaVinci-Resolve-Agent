"""One-shot offline audit of a single acknowledged, short-by-one XML batch.

No SDK commands are dispatched. Require the historical SDK getter results AND
a fresh independent read of the saved Resolve disk project after process exit.
This handles only terminal failure. Never infer that the import succeeded.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from bridges.resolve.ResolveBridge import BridgeOperationError
from providers.resolve.automatic_connection import wait_operation
from providers.resolve.marker_supervisor import Profile, read_active
from providers.resolve.project_library_catalogue import (
    MAX_DB_BYTES,
    _project,
    _stable_bytes,
    inspect_project_library,
)
from providers.resolve.render_process_recovery import _process_exit_proof
from providers.resolve.xml_partial_recovery import (
    _check,
    _digest,
    _proof,
    _read,
    settle,
    terminal_failure,
)

SCOPE = "original_native_append_getters_and_saved_disk_snapshot"


def native_items(
    traces: list[dict[str, Any]], journal: dict[str, Any]
) -> tuple[str, list[list[Any]]]:
    """Bind the single legacy batch to the timeline created by this operation."""
    reads = {
        "IsRenderingInProgress",
        "GetRootFolder",
        "GetClipList",
        "GetSubFolderList",
        "GetItemListInTrack",
    }
    writes = {
        "SaveProject": 1,
        "ExportProject": 1,
        "ImportMedia": 1,
        "CreateEmptyTimeline": 1,
        "SetSettings": 2,
        "SetStartTimecode": 1,
        "AddTrack": 1,
        "DeleteTrack": 1,
        "SetCurrentTimeline": 1,
        "AppendToTimeline": 1,
    }
    calls: dict[str, dict[str, Any]] = {}
    counts: Counter[str] = Counter()
    for entry in traces:
        call = entry["call"]
        _check(not entry["response"]["error"], "Native call failed.")
        if call["kind"] == "root":
            counts["root"] += 1
            continue
        method = call["method"]
        if method in reads:
            continue
        counts[method] += 1
        calls[method] = entry
    _check(counts == {"root": 1, **writes}, "Unsupported SDK call inventory.")
    trace = calls["AppendToTimeline"]
    reply = trace["response"]
    objects = reply["objects"]
    plan = journal["plan"]

    def get(ref: str, method: str, *args: Any) -> Any:
        seen = [
            v["result"]
            for v in objects[ref]["cache"]
            if v["method"] == method and v["arguments"] == {"a": list(args)}
        ]
        _check(len(seen) == 1, "Missing or ambiguous getter " + method)
        return seen[0]

    roots = [k for k, obj in objects.items() if obj["kind"] == "Resolve"]
    _check(len(roots) == 1, "Missing Resolve root.")
    pm = get(roots[0], "GetProjectManager")["r"]
    project = get(pm, "GetCurrentProject")["r"]
    timeline = get(project, "GetCurrentTimeline")["r"]
    _check(
        get(project, "GetUniqueId") == journal["project_id"]
        and get(timeline, "GetUniqueId") == journal["timeline_id"]
        and get(timeline, "GetName") == plan["name"]
        and get(timeline, "GetStartFrame") == plan["start_frame"]
        and get(project, "GetMediaPool")["r"] == trace["call"]["object"],
        "Native project, timeline, or pool changed.",
    )
    pool = trace["call"]["object"]
    create = calls["CreateEmptyTimeline"]
    select = calls["SetCurrentTimeline"]["call"]
    _check(
        create["call"]["arguments"] == {"a": [plan["name"]]}
        and create["response"]["result"] == {"r": timeline}
        and select["arguments"] == {"a": [{"r": timeline}]}
        and select["object"] == project
        and bool(calls["ImportMedia"]["response"]["result"]["a"]),
        "Unexpected timeline creation, selection or media import.",
    )
    for entry in traces:
        method = entry["call"].get("method")
        if method in {"SaveProject", "ExportProject"}:
            target = pm
        elif method in {"CreateEmptyTimeline", "ImportMedia"}:
            target = pool
        elif method in {"AddTrack", "DeleteTrack", "SetSettings", "SetStartTimecode"}:
            target = timeline
        elif method == "SetCurrentTimeline":
            target = project
        else:
            continue
        _check(
            entry["call"]["object"] == target
            and (
                method in {"CreateEmptyTimeline", "ImportMedia"}
                or entry["response"]["result"] is True
            ),
            "Unexpected native change.",
        )
    args = trace["call"]["arguments"]["a"]
    _check(len(args) == 1, "Unexpected append arguments.")
    batch = args[0]["a"]
    returned = reply["result"]["a"]
    clips = [v for v in plan["clips"] if v["kind"] == "video" and v["track"] == 1]
    _check(
        0 < len(batch) == len(returned) == min(20, len(clips)),
        "Incomplete append acknowledgement.",
    )
    items = []
    for req, obj, clip in zip(batch, returned, clips[: len(batch)], strict=True):
        item = obj["r"]
        source = get(item, "GetMediaPoolItem")["r"]
        start = clip["start"] + plan["start_frame"]
        duration = clip["duration"] - 1
        source_in = clip["source_in"]
        path = get(source, "GetClipProperty", "File Path")
        _check(
            len(req["m"]) == 6
            and dict(req["m"])
            == dict(
                mediaPoolItem={"r": source},
                startFrame=source_in,
                endFrame=source_in + duration,
                recordFrame=start,
                trackIndex=1,
                mediaType=1,
            ),
            "Unexpected append request.",
        )
        _check(
            get(item, "GetTrackTypeAndIndex") == {"a": ["video", 1]}
            and get(item, "GetStart", False) == start
            and get(item, "GetDuration", False) == duration > 0
            and get(item, "GetEnd", False) == start + duration
            and get(item, "GetSourceStartFrame") == source_in
            and get(item, "GetSourceEndFrame") == source_in + duration
            and path == clip["path"],
            "Unexpected native readback.",
        )
        uid = get(item, "GetUniqueId")
        _check(isinstance(uid, str) and bool(uid), "Missing item UUID.")
        items.append([uid, start, duration, source_in, path])
    _check(len(set(x[0] for x in items)) == len(items), "Duplicate item UUID.")
    return get(project, "GetName"), items


def saved_items(
    db: sqlite3.Connection, journal: dict[str, Any], expected: list[list[Any]]
) -> list[list[Any]]:
    for table in (
        "SM_Project_Sm2Timeline",
        "Sm2Timeline",
        "Sm2Sequence",
        "Sm2TiTrack",
        "Sm2TiItem_Sm2TiTrack",
        "Sm2TiItem",
    ):
        _check(
            db.execute(
                "SELECT type FROM sqlite_master WHERE name=?", (table,)
            ).fetchall()
            == [("table",)],
            "Unsupported saved timeline schema.",
        )
    project, timeline = journal["project_id"], journal["timeline_id"]
    _check(
        db.execute(
            """
      SELECT t.Name FROM SM_Project_Sm2Timeline p JOIN Sm2Timeline t
        ON t.Sm2Timeline_id=p.DbAssociate
      WHERE p.DbOwner=? AND t.Sm2Timeline_id=? LIMIT 2""",
            (project, timeline),
        ).fetchall()
        == [(journal["plan"]["name"],)],
        "Saved timeline ownership differs.",
    )
    rows = db.execute(
        """
      SELECT k.Type,k.Sm2TiTrack_id,h.DbIndex,h.DbAssociate,i.DbType,i.Start,
             i.Duration,i.[In],i.MediaFilePath
      FROM Sm2Timeline t JOIN Sm2Sequence s ON s.Sm2Sequence_id=t.Sequence
      JOIN Sm2TiTrack k ON k.Sequence=s.Sm2Sequence_id
      LEFT JOIN Sm2TiItem_Sm2TiTrack h ON h.DbOwner=k.Sm2TiTrack_id
      LEFT JOIN Sm2TiItem i ON i.Sm2TiItem_id=h.DbAssociate
      WHERE t.Sm2Timeline_id=? ORDER BY k.Type,h.DbIndex LIMIT 23""",
        (timeline,),
    ).fetchall()
    _check(
        len(rows) == len(expected) + 1
        and rows[-1][0] == 1
        and rows[-1][2:4] == (None, None)
        and all(
            r[0] == 0 and r[1] == rows[0][1] and r[2] == n and r[4] == "Sm2TiVideoClip"
            for n, r in enumerate(rows[:-1])
        ),
        "Unexpected track layout.",
    )

    def frame(value: Any) -> int:
        number = int(value)
        _check(value in (number, str(number)), "Invalid saved frame.")
        return number

    actual = [[r[3], frame(r[5]), frame(r[6]), frame(r[7]), r[8]] for r in rows[:-1]]
    _check(actual == expected, "Saved clips differ from native ACK and getters.")
    return actual


def verify_saved(profile: Profile, bundle: dict[str, Any]) -> dict[str, Any]:
    active = read_active(profile)
    _check(active == bundle["active"] and bundle["exited"], "Generation changed.")
    assert active is not None
    exit_proof = _process_exit_proof(active["process"])
    # Other processes may start or stop between two valid absence checks.
    exit_proof.pop("enumerated_process_count", None)
    journal = bundle["journal"]
    _check(journal["error"]["code"] == "XML_APPEND_UNCERTAIN", "Not an append failure.")
    trace_dir = Path(active["runtime"]) / "sdk-trace"
    paths = [Path(x) for x in bundle["evidence"] if Path(x).parent == trace_dir]
    _check(
        len(paths) <= 64 and sum(p.stat().st_size for p in paths) <= 64 * 1024 * 1024,
        "XML batch trace exceeds the offline audit bound.",
    )
    traces = [_read(p) for p in paths]
    name, items = native_items(traces, journal)
    identity = {"id": journal["project_id"], "name": name}
    _check(active["last_native_project"] == identity, "Wrong previous project.")
    cat = inspect_project_library(
        expected_database={"DbName": "Local Database", "DbType": "Disk"}
    )
    files = [
        Path(x) for x in cat["project_database_paths"] if Path(x).parent.name == name
    ]
    _check(
        len(files) == 1 and identity in cat["projects"], "Project missing or ambiguous."
    )
    data, proof = _stable_bytes(files[0], MAX_DB_BYTES, database=True)
    with tempfile.TemporaryDirectory(prefix="resolve-xml-audit-") as temp:
        private = Path(temp) / "copy.db"
        private.write_bytes(data)
        _check(_project(private) == identity, "Saved project changed.")
        with closing(
            sqlite3.connect(private.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            saved_items(db, journal, items)
    _check(
        _stable_bytes(files[0], MAX_DB_BYTES, database=True)[1] == proof,
        "Project changed during verification.",
    )
    return dict(
        verification_scope=SCOPE,
        native_verified=True,
        live_session_verified=False,
        native_writes_sent=0,
        automatic_resume_allowed=False,
        duplicate_created=False,
        matches_plan=False,
        project_id=identity["id"],
        timeline_id=journal["timeline_id"],
        items=items,
        process_exit=exit_proof,
        database_proof=proof,
        acknowledged_calls=len(traces),
    )


def audit(profile: Profile, key: str, confirm: bool = False) -> dict[str, Any]:
    with wait_operation(profile):
        owner_path = (
            profile.state_directory / "sdk-write-owners" / (_digest(key) + ".json")
        )
        previous = terminal_failure(profile, owner_path)
        if previous:
            _check(
                previous["observation"].get("verification_scope") == SCOPE,
                "Already reconciled by live recovery.",
            )
            return dict(previous["observation"])
        bundle = _proof(profile, key, exited=True)
        result = verify_saved(profile, bundle)
        if confirm:
            fresh = _proof(profile, key, exited=True)
            _check(
                fresh == bundle and verify_saved(profile, fresh) == result,
                "Saved state or native acknowledgement changed.",
            )
            settle(profile, fresh, result)
            final = terminal_failure(profile, owner_path)
            _check(
                final is not None and final["observation"] == result,
                "Terminal report failed readback.",
            )
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("key")
    parser.add_argument("--acknowledge-failure", action="store_true")
    args = parser.parse_args()
    try:
        result = audit(Profile.load(args.profile), args.key, args.acknowledge_failure)
    except BridgeOperationError as error:
        parser.exit(1, f"XML audit refused. {error}\n")
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        sqlite3.Error,
    ) as error:
        parser.exit(
            1, f"Cannot verify XML recovery evidence ({type(error).__name__}).\n"
        )
    print(
        json.dumps(
            dict(
                items=len(result["items"]),
                calls=result["acknowledged_calls"],
                matches_plan=result["matches_plan"],
                project=result["project_id"],
                timeline=result["timeline_id"],
                acknowledge=args.acknowledge_failure,
            )
        )
    )

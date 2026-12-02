"""The escalation journal and `ams escalations`: where the agent reads what the
deterministic decision layer could not settle by itself."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from ams.cli import main
from ams.decision import Action, Decision, JsonLinesEscalation, ServiceContext
from ams.escalations import (
    JOURNAL_NAME,
    EscalationJournal,
    format_record,
    journal_path,
    read_records,
)
from ams.events import LogLine, ServiceExited, Severity
from ams.schema import ServiceDecl, StartSpec
from ams.state import StateDir

DECL = ServiceDecl(id="web", start=StartSpec(argv=("true",)))
CTX = ServiceContext(DECL)
ESCALATE = Decision(Action.ESCALATE, "error line")


@pytest.fixture
def state(tmp_path: Path) -> StateDir:
    st = StateDir(tmp_path / "state")
    st.ensure()
    return st


def test_journal_lives_in_the_logs_dir_and_is_private(state: StateDir) -> None:
    journal = EscalationJournal(journal_path(state), source="harness")
    journal.append({"kind": "LogLine", "service_id": "web", "reason": "x"})
    path = state.logs_dir / JOURNAL_NAME
    assert path.is_file()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_each_record_is_one_line_with_a_timestamp_and_its_source(state: StateDir) -> None:
    journal = EscalationJournal(journal_path(state), source="core-sync")
    journal.append({"kind": "CoreSync", "service_id": "core", "reason": "a\nb"})
    lines = journal_path(state).read_text().splitlines()
    assert len(lines) == 1  # an embedded newline never splits a record
    rec = json.loads(lines[0])
    assert rec["source"] == "core-sync"
    assert rec["ts"].endswith("Z") and "T" in rec["ts"]
    assert rec["reason"] == "a\nb"


def test_json_lines_escalation_tees_into_the_journal(state: StateDir) -> None:
    out = io.StringIO()
    sink = JsonLinesEscalation(
        stream=out, journal=EscalationJournal(journal_path(state), source="harness")
    )
    sink.escalate(LogLine("web", "stderr", "boom", Severity.ERROR), ESCALATE, CTX)
    stdout_rec = json.loads(out.getvalue())
    [journal_rec] = read_records(journal_path(state))
    assert stdout_rec["kind"] == journal_rec["kind"] == "LogLine"
    assert journal_rec["service_id"] == "web" and journal_rec["source"] == "harness"


def test_a_broken_journal_never_breaks_escalation(tmp_path: Path) -> None:
    out = io.StringIO()
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    sink = JsonLinesEscalation(
        stream=out, journal=EscalationJournal(blocker / "escalations.jsonl", source="harness")
    )
    sink.escalate(ServiceExited("web", 1, 1, None, 0.1), ESCALATE, CTX)
    assert json.loads(out.getvalue())["kind"] == "ServiceExited"


def test_rotation_keeps_one_previous_file_and_reads_span_both(state: StateDir) -> None:
    path = journal_path(state)
    journal = EscalationJournal(path, source="harness", max_bytes=400)
    for i in range(20):
        journal.append({"kind": "LogLine", "service_id": "web", "reason": f"line {i}"})
    assert path.with_name(JOURNAL_NAME + ".1").is_file()
    assert path.stat().st_size <= 400 + 200
    reasons = [r["reason"] for r in read_records(path)]
    assert reasons[-1] == "line 19"
    assert reasons == sorted(reasons, key=lambda r: int(r.split()[1]))  # oldest first


def test_read_records_skips_garbage_lines(state: StateDir) -> None:
    path = journal_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"kind": "A", "service_id": "x"}\nnot json\n[1]\n{"kind": "B"}\n')
    assert [r["kind"] for r in read_records(path)] == ["A", "B"]


def test_human_format_strips_terminal_control_sequences() -> None:
    rec = {
        "ts": "2026-10-01T00:00:00Z",
        "source": "harness",
        "kind": "LogLine",
        "service_id": "web",
        "reason": "error line",
        "event": {"text": "\x1b[2J\x1b]0;pwned\x07evil\rtext"},
    }
    line = format_record(rec)
    assert "\x1b" not in line and "\x07" not in line and "\r" not in line
    assert "web" in line and "LogLine" in line and "evil" in line


def _seed(state: StateDir) -> None:
    j = EscalationJournal(journal_path(state), source="harness")
    j.append({"kind": "LogLine", "service_id": "web", "reason": "r1", "event": {"text": "t1"}})
    j.append({"kind": "ServiceExited", "service_id": "db", "reason": "r2", "event": {}})
    j.append({"kind": "LogLine", "service_id": "web", "reason": "r3", "event": {"text": "t3"}})


def test_cli_prints_the_newest_records(state: StateDir, capsys) -> None:
    _seed(state)
    rc = main(["escalations", "--state-dir", str(state.root), "-n", "2"])
    out = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert len(out) == 2 and "r2" in out[0] and "r3" in out[1]


def test_cli_filters_by_service_and_emits_json(state: StateDir, capsys) -> None:
    _seed(state)
    rc = main(["escalations", "--state-dir", str(state.root), "--service", "web", "--json"])
    recs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rc == 0
    assert [r["reason"] for r in recs] == ["r1", "r3"]


def test_cli_with_no_journal_says_so_and_succeeds(state: StateDir, capsys) -> None:
    rc = main(["escalations", "--state-dir", str(state.root)])
    assert rc == 0
    assert "no escalations" in capsys.readouterr().err


def _write_legacy(state: StateDir, **fields: object) -> None:
    path = journal_path(state)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": "2026-10-01T01:00:00Z", **fields}) + "\n")


def _cli(state: StateDir, *args: str) -> int:
    return main(["escalations", "--state-dir", str(state.root), *args])


def _ack_rows(state: StateDir) -> list[dict[str, str]]:
    return json.loads((state.logs_dir / "escalations.acks.json").read_text())


def test_append_generates_distinct_ids_and_preserves_supplied_id(state: StateDir) -> None:
    path = journal_path(state)
    journal = EscalationJournal(path, source="harness")
    assert journal.append({})
    assert journal.append({})
    assert journal.append({"id": "supplied"})
    ids = [row["id"] for row in read_records(path)]
    assert all(isinstance(id_, str) and id_ for id_ in ids)
    assert len(set(ids)) == 3 and ids[-1] == "supplied"


def test_legacy_listing_still_defaults_to_newest_50_in_the_old_format(
    state: StateDir, capsys
) -> None:
    path = journal_path(state)
    journal = EscalationJournal(path, source="harness")
    for i in range(53):
        assert journal.append({"id": f"a{i}", "reason": f"warning {i}"})
    assert _cli(state, "ack", "a52") == 0
    capsys.readouterr()
    expected = read_records(path)[-50:]
    assert _cli(state) == 0
    assert capsys.readouterr().out.splitlines() == [format_record(row) for row in expected]
    assert _cli(state, "--json") == 0
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == expected


def test_unacked_listing_filters_before_limit_and_preserves_raw_records(
    state: StateDir, capsys
) -> None:
    path = journal_path(state)
    _write_legacy(state, reason="ID-less", handled=True)
    journal = EscalationJournal(path, source="harness")
    assert journal.append({"id": "b", "ts": "2026-10-01T02:00:00Z", "extra": {"unknown": 1}})
    assert journal.append({"id": "c", "ts": "2026-10-01T03:00:00Z"})
    assert _cli(state, "ack", "c") == 0
    capsys.readouterr()
    records = read_records(path)
    assert _cli(state, "--unacked", "--json", "-n", "1") == 0
    assert json.loads(capsys.readouterr().out) == records[1]
    assert _cli(state, "--unacked", "--json", "-n", "0", "--since", "2026-10-01T02:00:00") == 0
    assert json.loads(capsys.readouterr().out) == records[1]
    assert _cli(state, "list", "--json") == 0
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == records[:2]
    for selection in (("--all",), ("list", "--all")):
        assert _cli(state, *selection, "--json", "-n", "0") == 0
        assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == records
    assert main(["escalations", "list", "--state-dir", str(state.root)]) == 0
    output = capsys.readouterr().out
    assert "id=b" in output and "id=c" not in output


def test_ack_exact_watcher_contract_is_idempotent_and_does_not_touch_newer_occurrence(
    state: StateDir, capsys
) -> None:
    path = journal_path(state)
    journal = EscalationJournal(path, source="harness")
    old, other, new = (f"2026-10-01T0{hour}:00:00Z" for hour in (1, 2, 3))
    assert journal.append({"id": "shared", "ts": old})
    assert journal.append({"id": "-other", "ts": other})
    before = path.read_bytes()
    cmd = (
        "ack",
        "--by",
        "ams-watch",
        "--note",
        "resolved:token",
        "--at",
        old,
        "--at",
        other,
        "--",
        "shared",
        "-other",
    )
    assert _cli(state, *cmd) == 0
    assert path.read_bytes() == before
    saved = _ack_rows(state)
    assert [(r["id"], r["ts"]) for r in saved] == [("shared", old), ("-other", other)]
    assert all(row["acked_at"].endswith("Z") for row in saved)
    assert all(row["by"] == "ams-watch" and row["note"] == "resolved:token" for row in saved)
    assert stat.S_IMODE((state.logs_dir / "escalations.acks.json").stat().st_mode) == 0o600
    rotated = path.with_name(JOURNAL_NAME + ".1")
    path.rename(rotated)
    assert journal.append({"id": "shared", "ts": new})
    assert _cli(state, *cmd) == 0
    assert _ack_rows(state) == saved
    # A delayed retry still works after the original records rotate out.
    path.replace(rotated)
    assert _cli(state, *cmd) == 0
    assert _ack_rows(state) == saved
    capsys.readouterr()
    assert _cli(state, "list", "--json") == 0
    assert json.loads(capsys.readouterr().out)["ts"] == new


def test_ack_rejects_unknown_wrong_timestamp_and_ambiguous_ids_atomically(
    state: StateDir, capsys
) -> None:
    journal = EscalationJournal(journal_path(state), source="harness")
    old, new = "2026-10-01T01:00:00Z", "2026-10-01T02:00:00Z"
    assert journal.append({"id": "present", "ts": old})
    assert journal.append({"id": "duplicate", "ts": old})
    assert journal.append({"id": "duplicate", "ts": new})
    for cmd, error in (
        (("ack", "present", "missing"), "missing"),
        (("ack", "--at", old, "--at", new, "--", "present", "present"), new),
        (("ack", "--at", old, "--", "present", "duplicate"), "--at"),
        (("ack", "present", "duplicate"), "ambiguous"),
        (("ack",), "ID"),
        (("ack", "--all-handled", "present"), "--all-handled"),
    ):
        assert _cli(state, *cmd) != 0
        assert error in capsys.readouterr().err
        assert not (state.logs_dir / "escalations.acks.json").exists()


def test_ack_all_handled_uses_only_explicit_journal_booleans_with_ids(
    state: StateDir, capsys
) -> None:
    path = journal_path(state)
    _write_legacy(state, handled=True)
    journal = EscalationJournal(path, source="harness")
    for id_, fields in (
        ("h", {"handled": True}),
        ("r", {"resolved": True}),
        ("false", {"handled": False, "resolved": False}),
        ("string", {"handled": "true"}),
        ("integer", {"handled": 1}),
        ("text", {"event": {"handled": True, "text": "resolved"}}),
        ("absent", {}),
    ):
        assert journal.append({"id": id_, **fields})
    assert _cli(state, "ack", "--all-handled", "--by", "operator") == 0
    assert [row["id"] for row in _ack_rows(state)] == ["h", "r"]
    capsys.readouterr()
    assert _cli(state, "list", "--json") == 0
    assert [json.loads(line).get("id") for line in capsys.readouterr().out.splitlines()] == [
        None,
        "false",
        "string",
        "integer",
        "text",
        "absent",
    ]


def test_ack_persists_across_processes_and_serializes_concurrent_writers(state: StateDir) -> None:
    path = journal_path(state)
    journal = EscalationJournal(path, source="harness")
    ids = [f"r{i}" for i in range(8)]
    for id_ in ids:
        assert journal.append({"id": id_})
    command = [sys.executable, "-m", "ams.cli", "escalations", "--state-dir", str(state.root)]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    before = path.read_bytes()
    procs = [subprocess.Popen([*command, "ack", id_], env=env) for id_ in ids]
    try:
        assert [proc.wait(timeout=10) for proc in procs] == [0] * len(ids)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    reopened = subprocess.run(
        [*command, "--unacked", "--json"], env=env, check=True, capture_output=True, timeout=10
    )
    assert reopened.stdout == b""
    assert {row["id"] for row in _ack_rows(state)} == set(ids)
    assert path.read_bytes() == before

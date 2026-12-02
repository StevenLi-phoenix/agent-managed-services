"""The escalation journal: the durable, queryable side of "escalate".

The decision layer is deterministic (``DecisionPolicy``): it suppresses noise,
restarts per policy and *escalates* what rules cannot settle. Escalations are
written as JSON lines to stdout -- which under systemd lands in journald,
interleaved with every other unit -- and, through this module, appended to
``<state>/logs/escalations.jsonl``. That file is what the agent (an operator
session such as Claude Code, started by a human) reads with
``ams escalations`` before it decides on a fix. See ``docs/agent-loop.md``.

Writers are the harness (``ams run``) and the one-shot timers
(``ams platform core sync``, backup); each new record carries ``id``, ``ts``
(UTC) and ``source``. A record is one ``write(2)`` on an ``O_APPEND`` fd, so concurrent
writers never interleave inside a line. Rotation keeps exactly one previous
file (``.1``); a rename racing another writer's append only puts that line in
``.1``, which :func:`read_records` reads too.

Records are untrusted: ``event.text`` is whatever a supervised process printed.
:func:`format_record` strips control characters before anything reaches a
terminal, and nothing here ever interprets a record's content.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ams.state import StateDir

log = logging.getLogger("ams.escalations")

JOURNAL_NAME = "escalations.jsonl"
ACKS_NAME = "escalations.acks.json"
#: Rotate past this size. ~8 MiB is tens of thousands of escalations: far more
#: than an operator reads, small enough to `grep` without thinking.
MAX_BYTES = 8 * 1024 * 1024
#: Longest field value :func:`format_record` prints.
MAX_FIELD_CHARS = 300

# C0/C1 controls (incl. ESC, BEL, CR), DEL; tabs and newlines become spaces.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_SPACE_RE = re.compile(r"[\t\n]+")


def journal_path(state: StateDir) -> Path:
    return state.logs_dir / JOURNAL_NAME


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class EscalationJournal:
    """Append-only JSONL file shared by every ams process on one state dir.

    ``append`` never raises: a full disk or a broken logs dir must not take an
    escalation down with it -- stdout still has the record. It returns whether
    the record reached the file, for the callers (``ams escalate``, ``ams intake``)
    that have no other copy.
    """

    path: Path
    source: str
    max_bytes: int = MAX_BYTES

    def append(self, record: Mapping[str, Any]) -> bool:
        envelope = {"ts": utc_now(), "source": self.source, **record}
        if "id" not in envelope:
            envelope["id"] = str(uuid4())
        line = json.dumps(envelope, default=str, sort_keys=False)
        data = (line + "\n").encode("utf-8", "replace")
        try:
            self.path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
            self._rotate_if_needed()
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        except OSError as e:
            log.warning("could not append to escalation journal %s: %s", self.path, e)
            return False
        return True

    def _rotate_if_needed(self) -> None:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        if size < self.max_bytes:
            return
        os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        log.info("rotated escalation journal %s (%d bytes)", self.path, size)


def _lines(path: Path) -> Iterator[str]:
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            yield from f
    except FileNotFoundError:
        return


def read_records(path: Path) -> list[dict[str, Any]]:
    """Every record in ``path.1`` then ``path``, oldest first; junk lines skipped."""
    out: list[dict[str, Any]] = []
    for p in (path.with_name(path.name + ".1"), path):
        for raw in _lines(p):
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


type RecordKey = tuple[str, str]


class AcknowledgmentError(ValueError):
    """An acknowledgment query or the stored acknowledgments are invalid."""


def record_key(rec: Mapping[str, Any]) -> RecordKey | None:
    id_, ts = rec.get("id"), rec.get("ts")
    if isinstance(id_, str) and id_ and isinstance(ts, str) and ts:
        return id_, ts
    return None


def read_acknowledgments(journal: Path) -> dict[RecordKey, dict[str, Any]]:
    """Read a complete snapshot, keyed by exact (id, ts), without taking the writer lock."""
    path = journal.with_name(ACKS_NAME)
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise AcknowledgmentError(f"{path}: invalid acknowledgment JSON") from e
    if not isinstance(rows, list):
        raise AcknowledgmentError(f"{path}: expected a list of acknowledgments")
    out: dict[RecordKey, dict[str, Any]] = {}
    for row in rows:
        key = record_key(row) if isinstance(row, dict) else None
        if key is None or key in out:
            raise AcknowledgmentError(f"{path}: invalid or duplicate acknowledgment key")
        out[key] = row
    return out


def _write_acknowledgments(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as f:
        tmp = Path(f.name)
        try:
            json.dump(rows, f, separators=(",", ":"))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def acknowledge(
    journal: Path,
    ids: Sequence[str],
    *,
    at: Sequence[str] = (),
    all_handled: bool = False,
    by: str | None = None,
    note: str | None = None,
) -> int:
    """Validate the whole batch, then durably commit only previously unacked keys."""
    if all_handled and (ids or at):
        raise AcknowledgmentError("--all-handled cannot be combined with IDs or --at")
    if not all_handled and not ids:
        raise AcknowledgmentError("supply at least one ID or --all-handled")
    if at and len(at) != len(ids):
        raise AcknowledgmentError("supply one --at timestamp per ID, in the same order")

    path = journal.with_name(ACKS_NAME)
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    # Lock a separate, stable inode: the data file is replaced rather than edited in place.
    lock = path.with_suffix(".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        acknowledgments = read_acknowledgments(journal)
        handled: dict[RecordKey, bool] = {}
        for rec in read_records(journal):
            key = record_key(rec)
            if key is not None:
                # Service output lives under `event` and is never interpreted as a verdict.
                resolved = rec.get("handled") is True or rec.get("resolved") is True
                handled[key] = handled.get(key, True) and resolved

        wanted = _ack_targets(ids, at, all_handled, handled, acknowledgments)
        added = 0
        now = utc_now()
        for key in wanted:
            if key in acknowledgments:
                continue
            id_, ts = key
            acknowledgments[key] = {"id": id_, "ts": ts, "acked_at": now, "by": by, "note": note}
            added += 1
        if added:
            _write_acknowledgments(path, list(acknowledgments.values()))
        return added
    finally:
        os.close(fd)


def _ack_targets(
    ids: Sequence[str],
    at: Sequence[str],
    all_handled: bool,
    handled: Mapping[RecordKey, bool],
    acknowledgments: Mapping[RecordKey, object],
) -> list[RecordKey]:
    if all_handled:
        return [key for key, is_handled in handled.items() if is_handled]
    if at:
        targets = list(zip(ids, at, strict=True))
        for key in targets:
            # A retry can arrive after rotation removed the original journal record.
            if key not in handled and key not in acknowledgments:
                id_, ts = key
                raise AcknowledgmentError(f"unknown escalation ID {id_!r} at {ts!r}")
        return targets

    by_id: dict[str, set[str]] = defaultdict(set)
    for id_, ts in handled.keys() | acknowledgments.keys():
        by_id[id_].add(ts)
    targets = []
    for id_ in ids:
        timestamps = by_id.get(id_)
        if not timestamps:
            raise AcknowledgmentError(f"unknown escalation ID {id_!r}")
        if len(timestamps) > 1:
            raise AcknowledgmentError(f"ambiguous escalation ID {id_!r}; use --at")
        (ts,) = timestamps
        targets.append((id_, ts))
    return targets


def _clean(value: Any) -> str:
    text = _SPACE_RE.sub(" ", str(value))
    text = _CONTROL_RE.sub("", text)
    if len(text) > MAX_FIELD_CHARS:
        text = text[: MAX_FIELD_CHARS - 1] + "…"
    return text


def format_record(rec: Mapping[str, Any], *, show_id: bool = False) -> str:
    """One terminal-safe line: ``ts source service kind reason | detail``."""
    event = rec.get("event") if isinstance(rec.get("event"), Mapping) else {}
    detail = ""
    for key in ("text", "detail", "cause", "error"):
        if isinstance(event, Mapping) and event.get(key):
            detail = str(event[key])
            break
    parts = [
        _clean(rec.get("ts", "?")),
        _clean(rec.get("source", "?")).ljust(9),
        _clean(rec.get("service_id") or "-").ljust(12),
        _clean(rec.get("kind", "?")).ljust(14),
        _clean(rec.get("reason", "")),
    ]
    if show_id:
        key = record_key(rec)
        parts.insert(1, f"id={_clean(key[0])}" if key is not None else "id=-")
    line = "  ".join(parts)
    return f"{line} | {_clean(detail)}" if detail else line

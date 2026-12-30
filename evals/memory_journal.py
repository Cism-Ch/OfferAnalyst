#!/usr/bin/env python3
"""
Project Memory Journal - durable, append-only decision & rationale memory.

Stores human-readable, agent-queryable memory in docs/memory/journal.jsonl
(one JSON event per line) and renders a human view in docs/memory/MEMORY.md.
Detailed local run telemetry is appended separately to the gitignored
.agents/telemetry/telemetry_history.jsonl file.

Event types: DECISION, FINDING, LESSON, QUESTION, TELEMETRY, STATUS.
Status is derived from STATUS events (never edited in place):
  OPEN | RESOLVED | SUPERSEDED | ESCALATED | ABANDONED

Commands:
  python evals/memory_journal.py add --type DECISION --title "..." --summary "..." --rationale "..."
  python evals/memory_journal.py decide --title "..." --summary "..." --rationale "..."
  python evals/memory_journal.py append --file draft.json
  python evals/memory_journal.py resolve MEM-YYYYMMDD-NNNN --status RESOLVED --note "..."
  python evals/memory_journal.py list [--open] [--status S] [--type T] [--json]
  python evals/memory_journal.py show MEM-YYYYMMDD-NNNN
  python evals/memory_journal.py summary [--json]
  python evals/memory_journal.py render [--out docs/memory/MEMORY.md]
  python evals/memory_journal.py validate [paths...]

Pure ASCII, Python stdlib only.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
JOURNAL_DIR = ROOT_DIR / "docs" / "memory"
JOURNAL_PATH = JOURNAL_DIR / "journal.jsonl"
MEMORY_MD_PATH = JOURNAL_DIR / "MEMORY.md"
TASKS_PATH = ROOT_DIR / "docs" / "TASKS.md"
TELEMETRY_HISTORY_PATH = ROOT_DIR / ".agents" / "telemetry" / "telemetry_history.jsonl"

SCHEMA_VERSION = "1.0"
VALID_TYPES = {"DECISION", "FINDING", "LESSON", "QUESTION", "TELEMETRY", "STATUS"}
ADD_TYPES = ("DECISION", "FINDING", "LESSON", "QUESTION", "TELEMETRY")
VALID_STATUSES = {"OPEN", "RESOLVED", "SUPERSEDED", "ESCALATED", "ABANDONED"}
STATUS_EVENT_STATUSES = ("RESOLVED", "SUPERSEDED", "ESCALATED", "ABANDONED")
ACTIVE_STATUSES = {"OPEN", "ESCALATED"}
CLOSED_STATUSES = {"RESOLVED", "SUPERSEDED", "ABANDONED"}
VALID_CONFIDENCE = {"HIGH", "MEDIUM", "LOW"}
VALID_KINDS = {"human", "agent", "skill"}

MAX_FILE_BYTES = 512_000
MAX_EVENT_BYTES = 32_768
MAX_TELEMETRY_HISTORY_BYTES = 2_000_000
TELEMETRY_KEEP_LINES = 2000

EVENT_ID_RE = re.compile(r"^MEM-(\d{8})-(\d{4})$")
HO_ID_RE = re.compile(r"^HO-\d{8}-\d{4}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TASK_ID_RE = re.compile(r"^TASK-[A-Z0-9]+(?:-[A-Z0-9]+)*$")
SPRINT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
RULE_ID_RE = re.compile(r"^R-[A-Z0-9]+(?:-[A-Z0-9]+)*$")
TAG_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,48}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

ALLOWED_KEYS = {
    "schema_version", "id", "type", "created_at", "actor", "task_id",
    "sprint_id", "handoff_id", "rule_ids", "title", "summary", "rationale",
    "alternatives", "evidence", "tags", "confidence", "status", "supersedes",
    "resolution", "open_questions", "next_review", "data", "source",
}


class JournalError(ValueError):
    """Raised when a memory journal event cannot be validated or appended."""


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _now_iso(now: datetime | None = None) -> str:
    return _utc_now(now).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_confined(raw_path: str) -> tuple[Path | None, str]:
    """Resolves a workspace-relative file path while rejecting traversal, symlinks, and external paths."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "Evidence path must be a non-empty string."
    raw = Path(raw_path.strip())
    if raw.is_absolute():
        return None, f"Evidence path must be workspace-relative: {raw_path}"
    current = ROOT_DIR
    for part in raw.parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            return None, f"Evidence path must not traverse a symlink: {raw_path}"
    resolved = (ROOT_DIR / raw).resolve()
    try:
        resolved.relative_to(ROOT_DIR.resolve())
    except ValueError:
        return None, f"Evidence path escapes workspace: {raw_path}"
    if not resolved.exists() or not resolved.is_file():
        return None, f"Evidence file not found: {raw_path}"
    return resolved, ""


def _task_exists(task_id: str) -> bool:
    candidates: list[Path] = [TASKS_PATH]
    archive_dir = ROOT_DIR / "docs" / "archive" / "tasks"
    if archive_dir.is_dir():
        candidates.extend(sorted(archive_dir.glob("*.md")))
    pattern = re.compile(rf"(?<![A-Z0-9-]){re.escape(task_id)}(?![A-Z0-9-])")
    for path in candidates:
        if not path.exists() or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if pattern.search(text):
            return True
    return False


def _find_secret(text: str) -> str | None:
    """Reuses security_audit.py secret patterns to reject credentials inside journal events."""
    try:
        import security_audit
    except Exception:
        return None
    combined = getattr(security_audit, "COMBINED_SECRET_RE", None)
    if combined is None or not combined.search(text):
        return None
    dummies = getattr(security_audit, "DUMMY_SECRET_LOWER", ())
    placeholder_re = getattr(security_audit, "SECRET_TEMPLATE_PLACEHOLDER_RE", None)
    for idx, line in enumerate(text.splitlines(), start=1):
        low = line.lower()
        if any(d in low for d in dummies):
            continue
        for pattern, label in getattr(security_audit, "SECRET_PATTERNS", []):
            match = pattern.search(line)
            if not match:
                continue
            if placeholder_re is not None and placeholder_re.search(match.group(0)):
                continue
            return f"Secret-like content detected at line {idx}: {label}"
    return None


def _serialize(event: dict) -> str:
    return json.dumps(event, ensure_ascii=True, sort_keys=True)


def _validate_text_field(event: dict, key: str, required: bool, max_len: int, errors: list[str]) -> None:
    value = event.get(key)
    if value is None:
        if required:
            errors.append(f"'{key}' is required.")
        return
    if not isinstance(value, str):
        errors.append(f"'{key}' must be a string.")
    elif required and not value.strip():
        errors.append(f"'{key}' must not be empty.")
    elif len(value) > max_len:
        errors.append(f"'{key}' exceeds {max_len} characters.")


def _validate_actor(actor: object, errors: list[str]) -> None:
    if not isinstance(actor, dict):
        errors.append("'actor' must be an object with kind and id.")
        return
    kind = actor.get("kind")
    aid = actor.get("id")
    if kind not in VALID_KINDS:
        errors.append(f"'actor.kind' must be one of {sorted(VALID_KINDS)}.")
    if not isinstance(aid, str) or not SAFE_ID_RE.match(aid):
        errors.append("'actor.id' must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}.")
    for opt in ("model", "role"):
        if opt in actor and (not isinstance(actor[opt], str) or len(actor[opt]) > 120):
            errors.append(f"'actor.{opt}' must be a string up to 120 characters.")


def _normalize_evidence(raw_items: object, errors: list[str], compute_missing: bool) -> list[dict]:
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        errors.append("'evidence' must be a list.")
        return []
    normalized: list[dict] = []
    for idx, item in enumerate(raw_items):
        label = f"evidence[{idx}]"
        if isinstance(item, str):
            entry = {"path": item.strip()}
        elif isinstance(item, dict):
            entry = {
                "path": item.get("path", ""),
                "sha256": item.get("sha256", ""),
            }
            if "note" in item:
                entry["note"] = item["note"]
        else:
            errors.append(f"{label} must be a path string or an object.")
            continue
        if "note" in entry and (not isinstance(entry["note"], str) or len(entry["note"]) > 300):
            errors.append(f"{label}.note must be a string up to 300 characters.")
        sha = entry.get("sha256", "")
        if sha and (not isinstance(sha, str) or not SHA256_RE.match(sha.strip().lower())):
            errors.append(f"{label}.sha256 must be 64 lowercase hex characters.")
            continue
        resolved, reason = _resolve_confined(entry.get("path", ""))
        if resolved is None:
            errors.append(f"{label}: {reason}")
            continue
        actual = _sha256_file(resolved)
        if sha:
            if sha.strip().lower() != actual:
                errors.append(f"{label}.sha256 does not match file content: {entry['path']}")
                continue
        elif compute_missing:
            entry["sha256"] = actual
        normalized.append(entry)
    return normalized


def validate_event(event: object, existing_ids: set[str] | None = None, check_artifacts: bool = True) -> list[str]:
    """Validates a single normalized memory journal event and returns error messages."""
    if not isinstance(event, dict):
        return ["Event must be a JSON object."]
    errors: list[str] = []
    unknown = sorted(set(event.keys()) - ALLOWED_KEYS)
    if unknown:
        errors.append(f"Unknown field(s): {', '.join(unknown)}.")

    if event.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"'schema_version' must be '{SCHEMA_VERSION}'.")

    ev_id = event.get("id")
    if not isinstance(ev_id, str) or not EVENT_ID_RE.match(ev_id):
        errors.append("'id' must match MEM-YYYYMMDD-NNNN.")

    ev_type = event.get("type")
    if ev_type not in VALID_TYPES:
        errors.append(f"'type' must be one of {sorted(VALID_TYPES)}.")

    created = _parse_iso_utc(event.get("created_at"))
    if created is None:
        errors.append("'created_at' must be an ISO-8601 timestamp.")

    _validate_actor(event.get("actor"), errors)

    _validate_text_field(event, "title", True, 200, errors)
    _validate_text_field(event, "summary", True, 4000, errors)
    _validate_text_field(event, "rationale", False, 8000, errors)
    _validate_text_field(event, "source", False, 120, errors)

    status = event.get("status")
    if ev_type == "STATUS":
        if status not in STATUS_EVENT_STATUSES:
            errors.append(f"STATUS event 'status' must be one of {list(STATUS_EVENT_STATUSES)}.")
    elif status not in VALID_STATUSES:
        errors.append(f"'status' must be one of {sorted(VALID_STATUSES)}.")

    if "confidence" in event and event.get("confidence") not in VALID_CONFIDENCE:
        errors.append(f"'confidence' must be one of {sorted(VALID_CONFIDENCE)}.")

    supersedes = event.get("supersedes")
    if ev_type == "STATUS":
        if not isinstance(supersedes, str) or not EVENT_ID_RE.match(supersedes):
            errors.append("STATUS event requires 'supersedes' referencing a MEM-YYYYMMDD-NNNN event.")
        elif existing_ids is not None and supersedes not in existing_ids:
            errors.append(f"STATUS event references unknown event: {supersedes}")
    elif supersedes is not None:
        if not isinstance(supersedes, str) or not EVENT_ID_RE.match(supersedes):
            errors.append("'supersedes' must reference a MEM-YYYYMMDD-NNNN event.")
        elif existing_ids is not None and supersedes not in existing_ids:
            errors.append(f"'supersedes' references unknown event: {supersedes}")

    resolution = event.get("resolution")
    if resolution is not None:
        if not isinstance(resolution, dict):
            errors.append("'resolution' must be an object.")
        else:
            allowed_res = {"at", "by", "ref", "note", "event_id"}
            extra = sorted(set(resolution.keys()) - allowed_res)
            if extra:
                errors.append(f"Unknown resolution field(s): {', '.join(extra)}.")
            for key in ("at", "ref", "note"):
                if key in resolution and not isinstance(resolution[key], str):
                    errors.append(f"'resolution.{key}' must be a string.")
    elif ev_type == "STATUS":
        errors.append("STATUS event requires a 'resolution' object with note or ref.")

    task_id = event.get("task_id")
    if task_id is not None:
        if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
            errors.append("'task_id' must match TASK-DOMAIN-XX.")
        elif existing_ids is not None and not _task_exists(task_id):
            errors.append(f"'task_id' not found in docs/TASKS.md: {task_id}")

    sprint_id = event.get("sprint_id")
    if sprint_id is not None and (not isinstance(sprint_id, str) or not SPRINT_ID_RE.match(sprint_id)):
        errors.append("'sprint_id' must be a short identifier.")

    handoff_id = event.get("handoff_id")
    if handoff_id is not None and (not isinstance(handoff_id, str) or not HO_ID_RE.match(handoff_id)):
        errors.append("'handoff_id' must match HO-YYYYMMDD-NNNN.")

    rule_ids = event.get("rule_ids")
    if rule_ids is not None:
        if not isinstance(rule_ids, list) or any(
            not isinstance(rid, str) or not RULE_ID_RE.match(rid) for rid in rule_ids
        ):
            errors.append("'rule_ids' must be a list of R-DOMAIN-XX identifiers.")

    tags = event.get("tags")
    if tags is not None:
        if not isinstance(tags, list) or any(
            not isinstance(tag, str) or not TAG_RE.match(tag) for tag in tags
        ):
            errors.append("'tags' must be a list of short identifiers.")

    alternatives = event.get("alternatives")
    if alternatives is not None:
        if not isinstance(alternatives, list):
            errors.append("'alternatives' must be a list.")
        else:
            for idx, alt in enumerate(alternatives):
                if not isinstance(alt, dict) or not isinstance(alt.get("option"), str) or not alt["option"].strip():
                    errors.append(f"alternatives[{idx}] must be an object with a non-empty 'option'.")
                elif not isinstance(alt.get("reason"), str) or not alt["reason"].strip():
                    errors.append(f"alternatives[{idx}] must include a non-empty 'reason'.")

    open_questions = event.get("open_questions")
    if open_questions is not None:
        if not isinstance(open_questions, list) or any(
            not isinstance(q, str) or not q.strip() for q in open_questions
        ):
            errors.append("'open_questions' must be a list of non-empty strings.")

    next_review = event.get("next_review")
    if next_review is not None:
        if not isinstance(next_review, str) or not DATE_RE.match(next_review):
            errors.append("'next_review' must use YYYY-MM-DD.")
        else:
            try:
                datetime.strptime(next_review, "%Y-%m-%d")
            except ValueError:
                errors.append("'next_review' must be a valid calendar date.")

    if "data" in event and not isinstance(event["data"], dict):
        errors.append("'data' must be an object.")

    evidence = event.get("evidence")
    if evidence is not None:
        if not isinstance(evidence, list):
            errors.append("'evidence' must be a list.")
        elif check_artifacts:
            # Validation re-checks confinement and hashes without mutating the event.
            ev_errors: list[str] = []
            _normalize_evidence(evidence, ev_errors, compute_missing=False)
            for err in ev_errors:
                errors.append(err)

    serialized = _serialize(event)
    if len(serialized.encode("utf-8")) > MAX_EVENT_BYTES:
        errors.append(f"Event exceeds {MAX_EVENT_BYTES} bytes.")
    secret = _find_secret(serialized)
    if secret:
        errors.append(secret)
    return errors


def _next_event_id(existing_ids: set[str], date_key: str) -> str:
    highest = 0
    for ev_id in existing_ids:
        match = EVENT_ID_RE.match(ev_id)
        if match and match.group(1) == date_key:
            highest = max(highest, int(match.group(2)))
    return f"MEM-{date_key}-{highest + 1:04d}"


def _prepare_event(draft: object, existing_ids: set[str], now: datetime | None = None) -> tuple[dict | None, list[str]]:
    if not isinstance(draft, dict):
        return None, ["Event must be a JSON object."]
    event = json.loads(json.dumps(draft))
    errors: list[str] = []
    event.setdefault("schema_version", SCHEMA_VERSION)

    created = event.get("created_at")
    if not created:
        created = _now_iso(now)
        event["created_at"] = created
    created_dt = _parse_iso_utc(created)
    if created_dt is None:
        errors.append("'created_at' must be an ISO-8601 timestamp.")
        date_key = _utc_now(now).strftime("%Y%m%d")
    else:
        date_key = created_dt.strftime("%Y%m%d")

    if not event.get("id"):
        event["id"] = _next_event_id(existing_ids, date_key)
    elif not isinstance(event.get("id"), str) or not EVENT_ID_RE.match(event["id"]):
        errors.append("'id' must match MEM-YYYYMMDD-NNNN.")
    elif event["id"] in existing_ids:
        errors.append(f"Event id already exists: {event['id']}")

    if event.get("type") != "STATUS" and "status" not in event:
        event["status"] = "OPEN"

    if event.get("type") == "STATUS" and "summary" not in event:
        event["summary"] = f"Status update for {event.get('supersedes', 'unknown')}."

    if "evidence" in event:
        event["evidence"] = _normalize_evidence(event.get("evidence"), errors, compute_missing=True)

    ref_ids = set(existing_ids)
    if isinstance(event.get("id"), str):
        ref_ids.add(event["id"])

    for err in validate_event(event, existing_ids=ref_ids):
        if err not in errors:
            errors.append(err)
    if errors:
        return None, errors

    event.setdefault("evidence", [])
    for ev in event.get("evidence", []):
        resolved, _ = _resolve_confined(ev["path"])
        if resolved is not None:
            try:
                ev["path"] = resolved.relative_to(ROOT_DIR.resolve()).as_posix()
            except ValueError:
                pass
    return event, []


def _read_raw_lines(path: Path) -> tuple[list[dict], list[str]]:
    events: list[dict] = []
    errors: list[str] = []
    if not path.exists():
        return events, errors
    if path.stat().st_size > MAX_FILE_BYTES * 20:
        errors.append(f"Journal file is unusually large: {path}")
    text = path.read_text(encoding="utf-8", errors="ignore")
    for idx, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"{path.name}:{idx}: invalid JSON ({exc})")
            continue
        if not isinstance(payload, dict):
            errors.append(f"{path.name}:{idx}: event must be a JSON object.")
            continue
        events.append(payload)
    return events, errors


def load_raw_events(path: Path | None = None) -> list[dict]:
    events, _ = _read_raw_lines(path or JOURNAL_PATH)
    return events


def append_events(drafts: list, now: datetime | None = None) -> list[dict]:
    """Validates and appends drafts atomically; raises JournalError without writing on any error."""
    if not isinstance(drafts, list):
        drafts = [drafts]
    raw_events, raw_errors = _read_raw_lines(JOURNAL_PATH)
    if raw_errors:
        raise JournalError("Existing journal is invalid: " + "; ".join(raw_errors[:5]))

    existing_ids = {str(e.get("id")) for e in raw_events if isinstance(e.get("id"), str)}
    prepared: list[dict] = []
    all_errors: list[str] = []
    sequential_ids = set(existing_ids)
    for idx, draft in enumerate(drafts):
        event, errors = _prepare_event(draft, sequential_ids, now=now)
        if errors:
            all_errors.extend(f"draft[{idx}]: {err}" for err in errors)
            continue
        if event is None:
            continue
        prepared.append(event)
        sequential_ids.add(event["id"])
    if all_errors:
        raise JournalError("; ".join(all_errors))

    JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    with JOURNAL_PATH.open("a", encoding="utf-8", newline="\n") as handle:
        for event in prepared:
            handle.write(_serialize(event) + "\n")
    return prepared


def append_event(draft: dict, now: datetime | None = None) -> dict:
    events = append_events([draft], now=now)
    return events[0]


def derive_entries(raw_events: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """Folds append-only STATUS events into effective entry statuses."""
    if raw_events is None:
        raw_events = load_raw_events()
    entries: dict[str, dict] = {}
    order: list[str] = []
    status_events: list[dict] = []

    for event in raw_events:
        if not isinstance(event, dict):
            continue
        ev_id = event.get("id")
        if not isinstance(ev_id, str) or not EVENT_ID_RE.match(ev_id):
            continue
        if event.get("type") == "STATUS":
            target_id = event.get("supersedes")
            status_events.append(event)
            if isinstance(target_id, str) and target_id in entries:
                target = entries[target_id]
                res = event.get("resolution") if isinstance(event.get("resolution"), dict) else {}
                target["effective_status"] = event.get("status", "RESOLVED")
                target["resolution"] = {
                    "at": event.get("created_at"),
                    "by": event.get("actor"),
                    "ref": res.get("ref", ""),
                    "note": res.get("note", event.get("summary", "")),
                    "event_id": ev_id,
                }
                target["superseded_by"] = ev_id
                target.setdefault("status_history", []).append({
                    "event_id": ev_id,
                    "at": event.get("created_at"),
                    "by": event.get("actor"),
                    "status": event.get("status"),
                    "note": res.get("note", ""),
                    "ref": res.get("ref", ""),
                })
            continue
        entry = dict(event)
        entry["effective_status"] = entry.get("status", "OPEN")
        entry["resolution"] = None
        entry["superseded_by"] = None
        entry["status_history"] = []
        entries[ev_id] = entry
        order.append(ev_id)

    for ev_id in order:
        entry = entries[ev_id]
        target_id = entry.get("supersedes")
        if isinstance(target_id, str) and target_id in entries and target_id != ev_id:
            old = entries[target_id]
            if old["effective_status"] not in CLOSED_STATUSES:
                old["effective_status"] = "SUPERSEDED"
                old["superseded_by"] = ev_id
                old.setdefault("status_history", []).append({
                    "event_id": ev_id,
                    "at": entry.get("created_at"),
                    "by": entry.get("actor"),
                    "status": "SUPERSEDED",
                    "note": f"Superseded by {ev_id}",
                    "ref": ev_id,
                })

    return [entries[eid] for eid in order], status_events


def list_entries(
    open_only: bool = False,
    status: str | None = None,
    event_type: str | None = None,
    task_id: str | None = None,
    handoff_id: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    entries, _ = derive_entries()
    result: list[dict] = []
    for entry in entries:
        eff_status = entry.get("effective_status", "OPEN")
        if open_only and eff_status not in ACTIVE_STATUSES:
            continue
        if status and eff_status != status:
            continue
        if event_type and entry.get("type") != event_type:
            continue
        if task_id and entry.get("task_id") != task_id:
            continue
        if handoff_id and entry.get("handoff_id") != handoff_id:
            continue
        result.append(entry)
    if limit is not None and limit >= 0:
        result = result[-limit:] if limit else []
    return result


def summarize_journal(raw_events: list[dict] | None = None) -> dict:
    entries, status_events = derive_entries(raw_events)
    open_entries = [e for e in entries if e.get("effective_status") in ACTIVE_STATUSES]
    by_type: dict[str, int] = {}
    by_status: dict[str, int] = {}
    open_by_type: dict[str, int] = {}
    for entry in entries:
        etype = str(entry.get("type", "UNKNOWN"))
        by_type[etype] = by_type.get(etype, 0) + 1
        eff = str(entry.get("effective_status", "OPEN"))
        by_status[eff] = by_status.get(eff, 0) + 1
    for entry in open_entries:
        etype = str(entry.get("type", "UNKNOWN"))
        open_by_type[etype] = open_by_type.get(etype, 0) + 1
    latest = None
    if entries:
        last = sorted(
            entries,
            key=lambda e: (str(e.get("created_at", "")), str(e.get("id", ""))),
        )[-1]
        latest = {
            "id": last.get("id"),
            "type": last.get("type"),
            "title": last.get("title"),
            "created_at": last.get("created_at"),
            "effective_status": last.get("effective_status"),
        }
    return {
        "total": len(entries),
        "open": len(open_entries),
        "closed": len(entries) - len(open_entries),
        "status_events": len(status_events),
        "by_type": by_type,
        "by_status": by_status,
        "open_by_type": open_by_type,
        "open_decisions": open_by_type.get("DECISION", 0),
        "open_findings": open_by_type.get("FINDING", 0),
        "open_questions": open_by_type.get("QUESTION", 0),
        "open_lessons": open_by_type.get("LESSON", 0),
        "latest": latest,
    }


def render_markdown(raw_events: list[dict] | None = None) -> str:
    entries, _ = derive_entries(raw_events)
    summary = summarize_journal(raw_events if raw_events is not None else load_raw_events())
    lines = [
        "# Project Memory Journal",
        "",
        "> Generated from `docs/memory/journal.jsonl` by `python evals/memory_journal.py render`.",
        "> Do not edit this file by hand; append events or resolve them through the journal CLI.",
        "",
        f"- **Generated:** `{_now_iso()}`",
        f"- **Entries:** `{summary['total']}` total | `{summary['open']}` open | `{summary['closed']}` closed",
        f"- **Open by type:** "
        + (", ".join(f"{k}={v}" for k, v in sorted(summary["open_by_type"].items())) or "none"),
        "",
    ]
    if not entries:
        lines.extend([
            "No memory entries recorded yet.",
            "",
            "Use `python evals/memory_journal.py decide --title \"...\" --summary \"...\" --rationale \"...\"`",
            "or `append --file <draft.json>` to start the project memory.",
            "",
        ])
        return "\n".join(lines)

    def _entry_block(entry: dict) -> list[str]:
        block = [
            f"### `{entry.get('id')}` - {entry.get('title', '')}",
            "",
            f"- **Type:** `{entry.get('type')}` | **Status:** `{entry.get('effective_status')}` | "
            f"**Confidence:** `{entry.get('confidence', 'UNSPECIFIED')}` | **Created:** `{entry.get('created_at')}`",
        ]
        actor = entry.get("actor") if isinstance(entry.get("actor"), dict) else {}
        actor_bits = f"{actor.get('kind', '?')}:{actor.get('id', '?')}"
        if actor.get("model"):
            actor_bits += f" ({actor['model']})"
        links: list[str] = []
        if entry.get("task_id"):
            links.append(f"task=`{entry['task_id']}`")
        if entry.get("sprint_id"):
            links.append(f"sprint=`{entry['sprint_id']}`")
        if entry.get("handoff_id"):
            links.append(f"handoff=`{entry['handoff_id']}`")
        if entry.get("supersedes"):
            links.append(f"supersedes=`{entry['supersedes']}`")
        if entry.get("rule_ids"):
            links.append("rules=" + ", ".join(f"`{r}`" for r in entry["rule_ids"]))
        block.append(f"- **Actor:** `{actor_bits}`" + (f" | **Links:** {' | '.join(links)}" if links else ""))
        block.append(f"- **Summary:** {entry.get('summary', '')}")
        if entry.get("rationale"):
            block.append(f"- **Rationale:** {entry['rationale']}")
        for alt in entry.get("alternatives", []) or []:
            block.append(f"- **Alternative rejected:** `{alt.get('option')}` - {alt.get('reason')}")
        for ev in entry.get("evidence", []) or []:
            note = f" ({ev['note']})" if ev.get("note") else ""
            block.append(f"- **Evidence:** `{ev.get('path')}` sha256=`{str(ev.get('sha256', ''))[:12]}`{note}")
        for question in entry.get("open_questions", []) or []:
            block.append(f"- **Open question:** {question}")
        if entry.get("next_review"):
            block.append(f"- **Next review:** `{entry['next_review']}`")
        if entry.get("tags"):
            block.append("- **Tags:** " + ", ".join(f"`{t}`" for t in entry["tags"]))
        resolution = entry.get("resolution")
        if isinstance(resolution, dict):
            ref = f" (ref: `{resolution['ref']}`)" if resolution.get("ref") else ""
            block.append(
                f"- **Resolution:** `{entry.get('effective_status')}` at `{resolution.get('at')}`{ref} - "
                f"{resolution.get('note', '')}"
            )
        block.append("")
        return block

    open_entries = [e for e in entries if e.get("effective_status") in ACTIVE_STATUSES]
    closed_entries = [e for e in entries if e.get("effective_status") not in ACTIVE_STATUSES]

    lines.extend(["## Open Items", ""])
    if open_entries:
        for entry in sorted(open_entries, key=lambda e: str(e.get("created_at", ""))):
            lines.extend(_entry_block(entry))
    else:
        lines.extend(["No open memory entries.", ""])

    lines.extend(["## Closed Items", ""])
    if closed_entries:
        lines.extend([
            "| ID | Type | Status | Created | Title | Resolution |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ])
        for entry in sorted(closed_entries, key=lambda e: str(e.get("created_at", "")), reverse=True):
            res = entry.get("resolution") if isinstance(entry.get("resolution"), dict) else {}
            note = str(res.get("note", "")).replace("|", "/")[:120]
            lines.append(
                f"| `{entry.get('id')}` | `{entry.get('type')}` | `{entry.get('effective_status')}` | "
                f"`{entry.get('created_at')}` | {entry.get('title', '')} | {note} |"
            )
        lines.append("")
        lines.extend(["### Closed Item Details", ""])
        for entry in sorted(closed_entries, key=lambda e: str(e.get("created_at", "")), reverse=True):
            lines.extend(_entry_block(entry))
    else:
        lines.extend(["No closed memory entries.", ""])

    return "\n".join(lines)


def append_telemetry_history(entry: dict, path: Path | None = None, now: datetime | None = None) -> Path | None:
    """Appends a rotated, secret-screened local telemetry record to telemetry_history.jsonl."""
    if not isinstance(entry, dict):
        return None
    target = path or TELEMETRY_HISTORY_PATH
    record = dict(entry)
    record.setdefault("schema_version", SCHEMA_VERSION)
    record.setdefault("recorded_at", _now_iso(now))
    record.setdefault("kind", "RUN")
    serialized = _serialize(record)
    if len(serialized.encode("utf-8")) > MAX_EVENT_BYTES:
        return None
    if _find_secret(serialized):
        return None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized + "\n")
        _rotate_telemetry_history(target)
    except OSError:
        return None
    return target


def _rotate_telemetry_history(path: Path) -> None:
    try:
        if path.stat().st_size <= MAX_TELEMETRY_HISTORY_BYTES:
            return
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        kept = [line for line in lines[-TELEMETRY_KEEP_LINES:] if line.strip()]
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        pass


def load_telemetry_history(limit: int = 200, path: Path | None = None) -> list[dict]:
    target = path or TELEMETRY_HISTORY_PATH
    events, _ = _read_raw_lines(target)
    if limit >= 0:
        return events[-limit:] if limit else []
    return events


def validate_journal_path(path: Path) -> list[str]:
    events, errors = _read_raw_lines(path)
    seen: set[str] = set()
    for idx, event in enumerate(events, start=1):
        ev_id = event.get("id")
        ev_errors = validate_event(event, existing_ids=seen)
        if isinstance(ev_id, str):
            if ev_id in seen:
                ev_errors.append(f"Duplicate event id: {ev_id}")
            seen.add(ev_id)
        for err in ev_errors:
            errors.append(f"{path.name}:event[{idx}] ({ev_id or 'no-id'}): {err}")
    return errors


def _human_summary(summary: dict) -> str:
    lines = [
        f"[SUMMARY] Memory Journal: {summary['total']} total | {summary['open']} open | {summary['closed']} closed",
        f"          Open decisions={summary['open_decisions']} findings={summary['open_findings']} "
        f"questions={summary['open_questions']} lessons={summary['open_lessons']}",
    ]
    latest = summary.get("latest")
    if latest:
        lines.append(
            f"          Latest: {latest.get('id')} [{latest.get('type')}/{latest.get('effective_status')}] "
            f"{latest.get('title')}"
        )
    return "\n".join(lines)


def _build_event_from_args(args: argparse.Namespace, event_type: str) -> dict:
    alternatives: list[dict] = []
    for raw in getattr(args, "alternative", []) or []:
        if "::" in raw:
            option, reason = raw.split("::", 1)
        else:
            option, reason = raw, "not specified"
        alternatives.append({"option": option.strip(), "reason": reason.strip() or "not specified"})
    actor = {"kind": args.actor_kind, "id": args.actor_id}
    if getattr(args, "model", None):
        actor["model"] = args.model
    draft: dict = {
        "type": event_type,
        "actor": actor,
        "title": args.title,
        "summary": args.summary,
        "status": args.status if event_type != "STATUS" else "RESOLVED",
        "source": getattr(args, "source", None) or "evals/memory_journal.py",
    }
    optional_map = {
        "rationale": args.rationale,
        "task_id": args.task_id,
        "sprint_id": args.sprint_id,
        "handoff_id": args.handoff_id,
        "confidence": args.confidence,
        "next_review": args.next_review,
    }
    for key, value in optional_map.items():
        if value:
            draft[key] = value
    list_fields = {
        "rule_ids": getattr(args, "rule_id", None),
        "tags": getattr(args, "tag", None),
        "evidence": getattr(args, "evidence", None),
        "open_questions": getattr(args, "open_question", None),
    }
    for key, value in list_fields.items():
        if value:
            draft[key] = list(value)
    if alternatives:
        draft["alternatives"] = alternatives
    return draft


def _add_common_event_args(parser: argparse.ArgumentParser, require_rationale: bool = False) -> None:
    parser.add_argument("--title", required=True, help="Short event title.")
    parser.add_argument("--summary", required=True, help="Concise summary of the event.")
    parser.add_argument("--rationale", required=require_rationale, default=None, help="Why this decision/finding exists.")
    parser.add_argument("--alternative", action="append", default=[], help="Rejected alternative as 'option::reason' (repeatable).")
    parser.add_argument("--evidence", action="append", default=[], help="Workspace-relative evidence path (repeatable).")
    parser.add_argument("--tag", action="append", default=[], help="Tag (repeatable).")
    parser.add_argument("--open-question", action="append", default=[], help="Open question (repeatable).")
    parser.add_argument("--rule-id", action="append", default=[], help="Linked R-DOM-XX rule id (repeatable).")
    parser.add_argument("--actor-kind", choices=sorted(VALID_KINDS), default="human", help="Actor kind.")
    parser.add_argument("--actor-id", default="user", help="Actor identifier.")
    parser.add_argument("--model", help="Optional model label for agent actors.")
    parser.add_argument("--task-id", help="Optional linked TASK-ID (must exist in docs/TASKS.md).")
    parser.add_argument("--sprint-id", help="Optional sprint identifier.")
    parser.add_argument("--handoff-id", help="Optional linked AHC-1 HO-ID.")
    parser.add_argument("--confidence", choices=sorted(VALID_CONFIDENCE), default="MEDIUM", help="Confidence level.")
    parser.add_argument("--status", choices=sorted(VALID_STATUSES), default="OPEN", help="Initial status.")
    parser.add_argument("--next-review", help="Optional review date (YYYY-MM-DD).")
    parser.add_argument("--source", help="Optional source label.")
    parser.add_argument("--json", action="store_true", help="Print JSON output.")


def _cmd_add(args: argparse.Namespace) -> int:
    draft = _build_event_from_args(args, args.type)
    event = append_event(draft)
    if args.json:
        print(json.dumps(event, indent=2, ensure_ascii=True))
    else:
        print(f"[OK] Appended {event['id']} [{event['type']}] status={event['status']}")
    return 0


def _cmd_decide(args: argparse.Namespace) -> int:
    draft = _build_event_from_args(args, "DECISION")
    event = append_event(draft)
    if args.json:
        print(json.dumps(event, indent=2, ensure_ascii=True))
    else:
        print(f"[OK] Recorded decision {event['id']} status={event['status']}")
    return 0


def _cmd_append(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"[FAIL] File not found: {path}", file=sys.stderr)
        return 2
    text = path.read_text(encoding="utf-8")
    drafts: list = []
    stripped = text.strip()
    if not stripped:
        print("[FAIL] Draft file is empty.", file=sys.stderr)
        return 2
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        payload = None
    if payload is not None:
        drafts = payload if isinstance(payload, list) else [payload]
    else:
        for idx, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                drafts.append(json.loads(line))
            except json.JSONDecodeError as exc:
                print(f"[FAIL] Invalid JSON on line {idx}: {exc}", file=sys.stderr)
                return 2
    events = append_events(drafts)
    if args.json:
        print(json.dumps(events, indent=2, ensure_ascii=True))
    else:
        for event in events:
            print(f"[OK] Appended {event['id']} [{event['type']}] status={event['status']}")
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    entries, _ = derive_entries()
    if not any(e.get("id") == args.event_id for e in entries):
        print(f"[FAIL] Unknown memory event: {args.event_id}", file=sys.stderr)
        return 2
    actor = {"kind": args.actor_kind, "id": args.actor_id}
    if args.model:
        actor["model"] = args.model
    resolution = {"note": args.note}
    if args.ref:
        resolution["ref"] = args.ref
    draft = {
        "type": "STATUS",
        "actor": actor,
        "title": f"Resolve {args.event_id} as {args.status}",
        "summary": args.summary or f"{args.event_id} -> {args.status}",
        "status": args.status,
        "supersedes": args.event_id,
        "resolution": resolution,
        "source": "evals/memory_journal.py",
    }
    event = append_event(draft)
    if args.json:
        print(json.dumps(event, indent=2, ensure_ascii=True))
    else:
        print(f"[OK] {args.event_id} -> {args.status} (status event {event['id']})")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    entries = list_entries(
        open_only=args.open,
        status=args.status,
        event_type=args.type,
        task_id=args.task_id,
        handoff_id=args.handoff_id,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(entries, indent=2, ensure_ascii=True))
        return 0
    if not entries:
        print("[INFO] No memory events match the filter.")
        return 0
    for entry in entries:
        links = []
        if entry.get("task_id"):
            links.append(f"task={entry['task_id']}")
        if entry.get("handoff_id"):
            links.append(f"handoff={entry['handoff_id']}")
        suffix = f" ({', '.join(links)})" if links else ""
        print(
            f"{entry.get('id')} [{entry.get('type')}/{entry.get('effective_status')}] "
            f"{entry.get('title', '')}{suffix}"
        )
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    entries, _ = derive_entries()
    for entry in entries:
        if entry.get("id") == args.event_id:
            print(json.dumps(entry, indent=2, ensure_ascii=True))
            return 0
    print(f"[FAIL] Unknown memory event: {args.event_id}", file=sys.stderr)
    return 2


def _cmd_summary(args: argparse.Namespace) -> int:
    summary = summarize_journal()
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=True))
    else:
        print(_human_summary(summary))
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    out_path = Path(args.out) if args.out else MEMORY_MD_PATH
    entries, _ = derive_entries()
    markdown = render_markdown(load_raw_events())
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(markdown, encoding="utf-8", newline="\n")
    print(f"[OK] Rendered {len(entries)} memory event(s) to {out_path}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    targets = [Path(p) for p in args.paths] if args.paths else [JOURNAL_PATH]
    files: list[Path] = []
    for target in targets:
        if target.is_dir():
            files.extend(sorted(target.glob("*.jsonl")))
        else:
            files.append(target)
    total_errors: list[str] = []
    if not args.paths and not JOURNAL_PATH.exists():
        print("[PASS] Memory journal not initialized yet (no docs/memory/journal.jsonl).")
        return 0
    for path in files:
        if not path.exists():
            total_errors.append(f"File not found: {path}")
            continue
        total_errors.extend(validate_journal_path(path))
    if total_errors:
        for err in total_errors:
            print(f"[FAIL] {err}")
        return 1
    print(f"[PASS] Memory journal valid: {len(files)} file(s), 0 errors.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RSI Project Memory Journal (append-only decisions & rationale).")
    sub = parser.add_subparsers(dest="command", required=True)

    add_p = sub.add_parser("add", help="Append a typed memory event from CLI flags.")
    add_p.add_argument("--type", required=True, choices=list(ADD_TYPES), help="Event type.")
    _add_common_event_args(add_p)
    add_p.set_defaults(func=_cmd_add)

    decide_p = sub.add_parser("decide", help="Record a DECISION with rationale and rejected alternatives.")
    _add_common_event_args(decide_p, require_rationale=True)
    decide_p.set_defaults(func=_cmd_decide, type="DECISION")

    append_p = sub.add_parser("append", help="Append event draft(s) from a JSON or JSONL file.")
    append_p.add_argument("--file", required=True, help="Draft JSON object, JSON list, or JSONL path.")
    append_p.add_argument("--json", action="store_true", help="Print JSON output.")
    append_p.set_defaults(func=_cmd_append)

    resolve_p = sub.add_parser("resolve", help="Append a STATUS event closing or escalating an entry.")
    resolve_p.add_argument("event_id", help="Target MEM-YYYYMMDD-NNNN id.")
    resolve_p.add_argument("--status", required=True, choices=list(STATUS_EVENT_STATUSES), help="New effective status.")
    resolve_p.add_argument("--note", required=True, help="Resolution note / rationale.")
    resolve_p.add_argument("--ref", default="", help="Reference: commit, handoff id, task id, or artifact path.")
    resolve_p.add_argument("--summary", help="Optional STATUS event summary.")
    resolve_p.add_argument("--actor-kind", choices=sorted(VALID_KINDS), default="human", help="Actor kind.")
    resolve_p.add_argument("--actor-id", default="user", help="Actor identifier.")
    resolve_p.add_argument("--model", help="Optional model label for agent actors.")
    resolve_p.add_argument("--json", action="store_true", help="Print JSON output.")
    resolve_p.set_defaults(func=_cmd_resolve)

    list_p = sub.add_parser("list", help="List derived memory entries.")
    list_p.add_argument("--open", action="store_true", help="Only OPEN or ESCALATED entries.")
    list_p.add_argument("--status", choices=sorted(VALID_STATUSES), help="Filter by effective status.")
    list_p.add_argument("--type", choices=sorted(VALID_TYPES - {"STATUS"}), help="Filter by event type.")
    list_p.add_argument("--task-id", help="Filter by linked TASK-ID.")
    list_p.add_argument("--handoff-id", help="Filter by linked HO-ID.")
    list_p.add_argument("--limit", type=int, help="Only return the last N entries.")
    list_p.add_argument("--json", action="store_true", help="Print JSON output.")
    list_p.set_defaults(func=_cmd_list)

    show_p = sub.add_parser("show", help="Print one derived memory entry as JSON.")
    show_p.add_argument("event_id", help="MEM-YYYYMMDD-NNNN id.")
    show_p.set_defaults(func=_cmd_show)

    summary_p = sub.add_parser("summary", help="Print memory journal counters and latest event.")
    summary_p.add_argument("--json", action="store_true", help="Print JSON output.")
    summary_p.set_defaults(func=_cmd_summary)

    render_p = sub.add_parser("render", help="Render docs/memory/MEMORY.md human view.")
    render_p.add_argument("--out", help="Optional output Markdown path (default: docs/memory/MEMORY.md).")
    render_p.set_defaults(func=_cmd_render)

    validate_p = sub.add_parser("validate", help="Validate journal files, evidence, tasks, and secrets.")
    validate_p.add_argument("paths", nargs="*", help="Optional files or directories (default: docs/memory/journal.jsonl).")
    validate_p.set_defaults(func=_cmd_validate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except JournalError as exc:
        print(f"[FAIL] Invalid memory event: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[FAIL] Memory journal I/O error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

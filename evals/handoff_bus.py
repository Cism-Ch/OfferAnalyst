#!/usr/bin/env python3
"""
Agent Handoff Contract v1 (AHC-1) - deterministic cross-skill / cross-agent handoff bus.

Each handoff or reply is an immutable JSON manifest stored in docs/handoffs/
as HO-YYYYMMDD-NNNN.json. Replies are new manifests linked by reply_to and
thread_id (no in-place mutation), giving a complete audit trail.

Commands:
  python evals/handoff_bus.py emit --file draft.json
  python evals/handoff_bus.py reply HO-YYYYMMDD-NNNN --outcome ACKNOWLEDGED --summary "..."
  python evals/handoff_bus.py inbox --to ai-gouvernance-auditor [--all] [--json]
  python evals/handoff_bus.py thread HO-YYYYMMDD-NNNN
  python evals/handoff_bus.py list [--open] [--json]
  python evals/handoff_bus.py validate [paths...]

Derived thread status (never stored mutably):
  OPEN -> ACKNOWLEDGED -> RESOLVED | ESCALATED

Pure ASCII, Python stdlib only.
"""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
HANDOFFS_DIR = ROOT_DIR / "docs" / "handoffs"
TASKS_PATH = ROOT_DIR / "docs" / "TASKS.md"

SCHEMA_VERSION = "1.0"
VALID_TYPES = {"handoff", "request", "response", "gate", "backlog"}
VALID_GATES = {"ALLOW", "WARN", "BLOCK", "ESCALATE"}
VALID_KINDS = {"skill", "agent", "human"}
MAX_FILE_BYTES = 512_000

HANDOFF_ID_RE = re.compile(r"^HO-(\d{8})-(\d{4})$")
ID_FILE_RE = re.compile(r"^HO-(\d{8})-(\d{4})\.json$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
TASK_ID_RE = re.compile(r"^TASK-[A-Z0-9]+(?:-[A-Z0-9]+)*$")
DOMAIN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

SEVERITIES = {"critical", "high", "medium", "low", "info"}


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _now_iso(now: datetime | None = None) -> str:
    return _utc_now(now).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _rel_posix(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT_DIR.resolve()).as_posix()
    except Exception:
        return str(path).replace("\\", "/")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_confined(raw_path: str) -> tuple[Path | None, str]:
    """Resolves a workspace-relative file path while rejecting traversal, symlinks, and external paths."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "Artifact path must be a non-empty string."
    raw = Path(raw_path.strip())
    if raw.is_absolute():
        return None, f"Artifact path must be workspace-relative: {raw_path}"
    current = ROOT_DIR
    for part in raw.parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            return None, f"Artifact path must not traverse a symlink: {raw_path}"
    resolved = (ROOT_DIR / raw).resolve()
    try:
        resolved.relative_to(ROOT_DIR.resolve())
    except ValueError:
        return None, f"Artifact path escapes workspace: {raw_path}"
    if not resolved.exists() or not resolved.is_file():
        return None, f"Artifact file not found: {raw_path}"
    return resolved, ""


def _skill_exists(skill_id: str) -> bool:
    if not SAFE_ID_RE.match(skill_id):
        return False
    for base in (ROOT_DIR / "skills", ROOT_DIR / ".agents" / "skills"):
        if (base / skill_id / "SKILL.md").exists():
            return True
    return False


def _task_exists(task_id: str) -> bool:
    if not TASKS_PATH.exists():
        return False
    text = TASKS_PATH.read_text(encoding="utf-8", errors="ignore")
    return re.search(rf"(?<![A-Z0-9-]){re.escape(task_id)}(?![A-Z0-9-])", text) is not None


def _find_secret(text: str) -> str | None:
    """Reuses security_audit.py secret patterns to reject credentials inside manifests."""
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
            return f"Secret-like content in manifest at line {idx}: {label}"
    return None


def _validate_actor(actor: object, field: str) -> list[str]:
    if not isinstance(actor, dict):
        return [f"{field} must be an object with kind and id."]
    errors: list[str] = []
    kind = actor.get("kind")
    aid = actor.get("id")
    if kind not in VALID_KINDS:
        errors.append(f"{field}.kind must be one of {sorted(VALID_KINDS)}.")
    if not isinstance(aid, str) or not SAFE_ID_RE.match(aid):
        errors.append(f"{field}.id must match [A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}.")
    elif kind == "skill" and not _skill_exists(aid):
        errors.append(f"{field}.id skill not found in skills/ or .agents/skills/: {aid}")
    for opt in ("agent", "role"):
        if opt in actor and not isinstance(actor[opt], str):
            errors.append(f"{field}.{opt} must be a string.")
    return errors


def validate_manifest(manifest: object) -> list[str]:
    """Validates an AHC-1 manifest object and returns a list of error messages."""
    if not isinstance(manifest, dict):
        return ["Manifest must be a JSON object."]
    errors: list[str] = []

    required = (
        "schema_version", "id", "thread_id", "reply_to", "created_at",
        "type", "from", "to", "gate", "domain", "outcome", "summary",
    )
    for key in required:
        if key not in manifest:
            errors.append(f"Missing required field: {key}")

    if manifest.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCHEMA_VERSION}'.")

    hid = manifest.get("id")
    if not isinstance(hid, str) or not HANDOFF_ID_RE.match(hid):
        errors.append("id must match HO-YYYYMMDD-NNNN.")

    tid = manifest.get("thread_id")
    if not isinstance(tid, str) or not HANDOFF_ID_RE.match(tid):
        errors.append("thread_id must match HO-YYYYMMDD-NNNN.")

    reply_to = manifest.get("reply_to")
    if reply_to is not None:
        if not isinstance(reply_to, str) or not HANDOFF_ID_RE.match(reply_to):
            errors.append("reply_to must be null or HO-YYYYMMDD-NNNN.")
        elif reply_to == hid:
            errors.append("reply_to must reference a different handoff id.")

    created_at = manifest.get("created_at")
    if not isinstance(created_at, str):
        errors.append("created_at must be an ISO-8601 timestamp string.")
    else:
        try:
            parsed = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                errors.append("created_at must include timezone information.")
        except ValueError:
            errors.append("created_at must be a valid ISO-8601 timestamp.")

    mtype = manifest.get("type")
    if mtype not in VALID_TYPES:
        errors.append(f"type must be one of {sorted(VALID_TYPES)}.")
    elif mtype == "response" and reply_to is None:
        errors.append("type 'response' requires reply_to.")

    gate = manifest.get("gate")
    if gate not in VALID_GATES:
        errors.append(f"gate must be one of {sorted(VALID_GATES)}.")

    domain = manifest.get("domain")
    if not isinstance(domain, str) or not DOMAIN_RE.match(domain):
        errors.append("domain must match [A-Za-z0-9_.-]{1,64}.")

    outcome = manifest.get("outcome")
    if not isinstance(outcome, str) or not outcome.strip() or len(outcome) > 80:
        errors.append("outcome must be a non-empty string (max 80 chars).")

    summary = manifest.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 500:
        errors.append("summary must be a non-empty string (max 500 chars).")

    errors.extend(_validate_actor(manifest.get("from"), "from"))
    errors.extend(_validate_actor(manifest.get("to"), "to"))

    task_id = manifest.get("task_id")
    if task_id is not None:
        if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
            errors.append("task_id must match TASK-<DOMAIN>-XX when provided.")
        elif not _task_exists(task_id):
            errors.append(f"task_id not found in docs/TASKS.md: {task_id}")

    for field in ("artifacts", "findings", "actions", "limitations"):
        if field in manifest and not isinstance(manifest[field], list):
            errors.append(f"{field} must be a list.")

    artifacts = manifest.get("artifacts")
    if isinstance(artifacts, list):
        seen_paths: set[str] = set()
        for idx, art in enumerate(artifacts):
            prefix = f"artifacts[{idx}]"
            if not isinstance(art, dict):
                errors.append(f"{prefix} must be an object.")
                continue
            raw_path = art.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                errors.append(f"{prefix}.path must be a non-empty string.")
                continue
            resolved, err = _resolve_confined(raw_path)
            if err or resolved is None:
                errors.append(f"{prefix}.path: {err}")
                continue
            norm_rel = _rel_posix(resolved)
            if norm_rel in seen_paths:
                errors.append(f"{prefix}.path duplicate artifact: {norm_rel}")
            seen_paths.add(norm_rel)
            kind = art.get("kind", "file")
            if not isinstance(kind, str) or not kind.strip():
                errors.append(f"{prefix}.kind must be a non-empty string.")
            sha = art.get("sha256")
            if not isinstance(sha, str) or not SHA256_RE.match(sha.lower()):
                errors.append(f"{prefix}.sha256 missing or invalid (expected 64 hex chars).")
            else:
                try:
                    actual = _sha256_file(resolved)
                except Exception as exc:
                    errors.append(f"{prefix}.sha256 cannot read artifact: {exc}")
                else:
                    if actual != sha.lower():
                        errors.append(f"{prefix}.sha256 does not match artifact content: {norm_rel}")

    findings = manifest.get("findings")
    if isinstance(findings, list):
        for idx, finding in enumerate(findings):
            prefix = f"findings[{idx}]"
            if not isinstance(finding, dict):
                errors.append(f"{prefix} must be an object.")
                continue
            if not isinstance(finding.get("ref"), str) or not finding["ref"].strip():
                errors.append(f"{prefix}.ref must be a non-empty string.")
            sev = finding.get("severity")
            if not isinstance(sev, str) or sev.lower() not in SEVERITIES:
                errors.append(f"{prefix}.severity must be one of {sorted(SEVERITIES)}.")
            if "status" in finding and (not isinstance(finding["status"], str) or not finding["status"].strip()):
                errors.append(f"{prefix}.status must be a non-empty string when provided.")
            evidence = finding.get("evidence")
            if evidence is not None and not (
                isinstance(evidence, str)
                or (isinstance(evidence, list) and all(isinstance(item, str) for item in evidence))
            ):
                errors.append(f"{prefix}.evidence must be a string or list of strings.")
            if "notes" in finding and not isinstance(finding["notes"], str):
                errors.append(f"{prefix}.notes must be a string.")

    actions = manifest.get("actions")
    if isinstance(actions, list):
        for idx, action in enumerate(actions):
            prefix = f"actions[{idx}]"
            if not isinstance(action, dict):
                errors.append(f"{prefix} must be an object.")
                continue
            if not isinstance(action.get("id"), str) or not action["id"].strip():
                errors.append(f"{prefix}.id must be a non-empty string.")
            if not isinstance(action.get("description"), str) or not action["description"].strip():
                errors.append(f"{prefix}.description must be a non-empty string.")
            for opt in ("owner", "priority"):
                if opt in action and not isinstance(action[opt], str):
                    errors.append(f"{prefix}.{opt} must be a string.")
            if "due" in action and action["due"] is not None and not isinstance(action["due"], str):
                errors.append(f"{prefix}.due must be a string or null.")

    limitations = manifest.get("limitations")
    if isinstance(limitations, list) and not all(isinstance(item, str) for item in limitations):
        errors.append("limitations must be a list of strings.")

    secret_issue = _find_secret(json.dumps(manifest, indent=2, ensure_ascii=True))
    if secret_issue:
        errors.append(secret_issue)

    return errors


def _next_handoff_id(now: datetime | None = None) -> str:
    day = _utc_now(now).strftime("%Y%m%d")
    seq = 0
    if HANDOFFS_DIR.exists():
        for path in HANDOFFS_DIR.glob("HO-*.json"):
            match = ID_FILE_RE.match(path.name)
            if match and match.group(1) == day:
                try:
                    seq = max(seq, int(match.group(2)))
                except ValueError:
                    continue
    return f"HO-{day}-{seq + 1:04d}"


def emit_handoff(draft: object, now: datetime | None = None) -> tuple[dict | None, list[str]]:
    """Validates a manifest draft, fills generated id/hashes, and writes docs/handoffs/<id>.json."""
    if not isinstance(draft, dict):
        return None, ["Manifest draft must be a JSON object."]
    try:
        manifest = json.loads(json.dumps(draft))
    except Exception as exc:
        return None, [f"Manifest draft is not JSON-serializable: {exc}"]

    manifest.setdefault("schema_version", SCHEMA_VERSION)
    manifest.setdefault("reply_to", None)
    if not manifest.get("created_at"):
        manifest["created_at"] = _now_iso(now)
    if not isinstance(manifest.get("id"), str) or not manifest["id"].strip():
        manifest["id"] = _next_handoff_id(now)
    if not isinstance(manifest.get("thread_id"), str) or not manifest["thread_id"].strip():
        manifest["thread_id"] = manifest["id"]
    for field in ("artifacts", "findings", "actions", "limitations"):
        if field not in manifest:
            manifest[field] = []

    artifacts = manifest.get("artifacts")
    if isinstance(artifacts, list):
        for art in artifacts:
            if not isinstance(art, dict):
                continue
            raw_path = art.get("path")
            if not isinstance(raw_path, str):
                continue
            resolved, err = _resolve_confined(raw_path)
            if err or resolved is None:
                continue
            art["path"] = _rel_posix(resolved)
            if not isinstance(art.get("kind"), str) or not art["kind"].strip():
                art["kind"] = "file"
            sha = art.get("sha256")
            if not isinstance(sha, str) or not sha.strip():
                art["sha256"] = _sha256_file(resolved)
            else:
                art["sha256"] = sha.strip().lower()

    errors = validate_manifest(manifest)
    if errors:
        return None, errors

    dst = HANDOFFS_DIR / f"{manifest['id']}.json"
    if dst.exists():
        return None, [f"Handoff ID already exists: {manifest['id']}"]

    HANDOFFS_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest, indent=2, ensure_ascii=True) + "\n"
    try:
        with dst.open("x", encoding="utf-8") as handle:
            handle.write(payload)
    except FileExistsError:
        return None, [f"Handoff ID already exists: {manifest['id']}"]
    return manifest, []


def _message_sort_key(message: dict) -> tuple[str, str]:
    return (str(message.get("created_at", "")), str(message.get("id", "")))


def load_handoffs(directory: Path | None = None) -> tuple[list[dict], list[str]]:
    """Loads all JSON manifests from docs/handoffs/ without mutating state."""
    target = directory if directory is not None else HANDOFFS_DIR
    manifests: list[dict] = []
    errors: list[str] = []
    if not target.exists():
        return manifests, errors
    for path in sorted(target.glob("*.json")):
        if path.is_symlink():
            errors.append(f"{path.name}: symlink not allowed in docs/handoffs/")
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                errors.append(f"{path.name}: manifest exceeds {MAX_FILE_BYTES} bytes")
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{path.name}: invalid JSON: {exc}")
            continue
        if not isinstance(data, dict):
            errors.append(f"{path.name}: manifest must be a JSON object")
            continue
        manifests.append(data)
    return manifests, errors


def _group_threads(messages: list[dict]) -> dict[str, list[dict]]:
    threads: dict[str, list[dict]] = {}
    for message in messages:
        thread_id = str(message.get("thread_id") or message.get("id") or "UNKNOWN")
        threads.setdefault(thread_id, []).append(message)
    for thread_id in threads:
        threads[thread_id].sort(key=_message_sort_key)
    return threads


def derive_thread_status(messages: list[dict]) -> str:
    """Derives a thread status from its immutable message list (no mutable field)."""
    if not messages:
        return "OPEN"
    ordered = sorted(messages, key=_message_sort_key)
    replies = [m for m in ordered if m.get("reply_to") is not None]
    if not replies:
        return "OPEN"
    latest = replies[-1]
    outcome = str(latest.get("outcome", "")).strip().upper()
    if latest.get("gate") == "ESCALATE" or outcome in {"ESCALATED", "BLOCKED", "BLOCK"}:
        return "ESCALATED"
    if outcome in {"RESOLVED", "CLOSED", "FIXED", "APPROVED", "PASS"}:
        return "RESOLVED"
    if outcome in {"ACKNOWLEDGED", "ACK", "ACCEPTED", "RECORDED", "IN_PROGRESS", "RECEIVED"}:
        return "ACKNOWLEDGED"
    return "OPEN"


def emit_reply(
    target_id: str,
    outcome: str,
    summary: str,
    gate: str = "ALLOW",
    from_actor: dict | None = None,
    to_actor: dict | None = None,
    artifacts: list[str] | None = None,
    extra: dict | None = None,
    now: datetime | None = None,
) -> tuple[dict | None, list[str]]:
    """Creates a new immutable response manifest linked to target_id by reply_to/thread_id."""
    manifests, _ = load_handoffs()
    target = next((m for m in manifests if m.get("id") == target_id), None)
    if target is None:
        return None, [f"Target handoff not found: {target_id}"]

    draft = dict(extra) if isinstance(extra, dict) else {}
    draft.pop("id", None)
    draft["type"] = draft.get("type") or "response"
    if from_actor is not None:
        draft["from"] = from_actor
    elif "from" not in draft:
        draft["from"] = dict(target.get("to") or {})
    if to_actor is not None:
        draft["to"] = to_actor
    elif "to" not in draft:
        draft["to"] = dict(target.get("from") or {})
    draft["gate"] = gate
    draft["outcome"] = outcome
    draft["summary"] = summary
    draft["thread_id"] = target.get("thread_id") or target.get("id")
    draft["reply_to"] = target.get("id")
    draft["domain"] = draft.get("domain") or target.get("domain") or "general"
    if "task_id" not in draft and target.get("task_id"):
        draft["task_id"] = target["task_id"]

    existing = draft.get("artifacts") if isinstance(draft.get("artifacts"), list) else []
    merged = list(existing)
    for artifact_path in artifacts or []:
        merged.append({"path": artifact_path, "kind": "file"})
    draft["artifacts"] = merged
    return emit_handoff(draft, now=now)


def validate_handoffs_dir(directory: Path | None = None) -> tuple[int, list[str]]:
    """Validates every manifest in a directory plus cross-file thread/reply integrity."""
    target = directory if directory is not None else HANDOFFS_DIR
    if not target.exists():
        if directory is not None:
            return 0, [f"Handoffs directory not found: {target}"]
        return 0, []
    if not target.is_dir():
        return 0, [f"Not a directory: {target}"]

    errors: list[str] = []
    manifests: list[dict] = []
    by_id: dict[str, dict] = {}
    files = sorted(target.glob("*.json"))
    for path in files:
        errors.extend(validate_manifest_file(path))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        hid = data.get("id")
        if isinstance(hid, str):
            if hid in by_id:
                errors.append(f"{path.name}: duplicate manifest id {hid}")
            by_id[hid] = data
        manifests.append(data)

    for manifest in manifests:
        hid = manifest.get("id")
        reply_to = manifest.get("reply_to")
        thread_id = manifest.get("thread_id")
        if reply_to is None:
            if isinstance(hid, str) and isinstance(thread_id, str) and hid != thread_id:
                errors.append(f"{hid}: root manifest thread_id must equal id")
        elif isinstance(reply_to, str):
            parent = by_id.get(reply_to)
            if parent is None:
                errors.append(f"{hid}: reply_to references missing handoff {reply_to}")
            elif parent.get("thread_id") != thread_id:
                errors.append(
                    f"{hid}: thread_id '{thread_id}' does not match parent thread_id '{parent.get('thread_id')}'"
                )
    return len(files), errors


def validate_manifest_file(path: Path) -> list[str]:
    if path.is_symlink():
        return [f"{path.name}: symlink not allowed in docs/handoffs/"]
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return [f"{path.name}: manifest exceeds {MAX_FILE_BYTES} bytes"]
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"{path.name}: invalid JSON: {exc}"]
    if not isinstance(data, dict):
        return [f"{path.name}: manifest must be a JSON object"]
    errors = [f"{path.name}: {error}" for error in validate_manifest(data)]
    hid = data.get("id")
    if isinstance(hid, str) and path.name != f"{hid}.json":
        errors.append(f"{path.name}: filename must match manifest id ({hid}.json)")
    return errors


def _summarize_message(message: dict, status: str) -> dict:
    src = message.get("from") if isinstance(message.get("from"), dict) else {}
    dst = message.get("to") if isinstance(message.get("to"), dict) else {}
    return {
        "id": message.get("id"),
        "thread_id": message.get("thread_id"),
        "thread_status": status,
        "type": message.get("type"),
        "from": src.get("id"),
        "to": dst.get("id"),
        "gate": message.get("gate"),
        "outcome": message.get("outcome"),
        "task_id": message.get("task_id"),
        "summary": message.get("summary"),
        "created_at": message.get("created_at"),
        "reply_to": message.get("reply_to"),
    }


def list_handoffs(open_only: bool = False, directory: Path | None = None) -> list[dict]:
    """Lists handoff threads (root summary + derived status), optionally only non-resolved ones."""
    messages, _ = load_handoffs(directory)
    threads = _group_threads(messages)
    items: list[dict] = []
    for thread_id, msgs in threads.items():
        ordered = sorted(msgs, key=_message_sort_key)
        roots = [m for m in ordered if m.get("reply_to") is None]
        root = roots[0] if roots else ordered[0]
        status = derive_thread_status(ordered)
        if open_only and status == "RESOLVED":
            continue
        item = _summarize_message(root, status)
        item["thread_id"] = thread_id
        last_dst = ordered[-1].get("to") if isinstance(ordered[-1].get("to"), dict) else {}
        item["current_to"] = last_dst.get("id")
        item["message_count"] = len(ordered)
        items.append(item)
    items.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
    return items


def inbox_handoffs(to_id: str, include_answered: bool = False, directory: Path | None = None) -> list[dict]:
    """Lists messages addressed to to_id, by default hiding messages that already have a reply."""
    messages, _ = load_handoffs(directory)
    threads = _group_threads(messages)
    status_by_thread = {tid: derive_thread_status(msgs) for tid, msgs in threads.items()}
    replied_ids = {m.get("reply_to") for m in messages if m.get("reply_to")}
    items: list[dict] = []
    for message in messages:
        dst = message.get("to") if isinstance(message.get("to"), dict) else {}
        if dst.get("id") != to_id:
            continue
        if not include_answered and message.get("id") in replied_ids:
            continue
        thread_id = message.get("thread_id") or message.get("id")
        items.append(_summarize_message(message, status_by_thread.get(thread_id, "OPEN")))
    items.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
    return items


def get_thread(identifier: str, directory: Path | None = None) -> dict:
    """Returns the full message list and derived status for a message/thread identifier."""
    messages, errors = load_handoffs(directory)
    threads = _group_threads(messages)
    target = next((m for m in messages if m.get("id") == identifier), None)
    if target is None:
        if identifier in threads:
            thread_id = identifier
        else:
            return {"error": f"Handoff not found: {identifier}", "validation_errors": errors}
    else:
        thread_id = str(target.get("thread_id") or target.get("id"))
    ordered = sorted(threads.get(thread_id, []), key=_message_sort_key)
    return {
        "thread_id": thread_id,
        "status": derive_thread_status(ordered),
        "message_count": len(ordered),
        "messages": ordered,
        "validation_errors": errors,
    }


def summarize_handoffs(directory: Path | None = None) -> dict:
    """Aggregates open/resolved/escalated threads and current ownership for --pulse."""
    messages, errors = load_handoffs(directory)
    threads = _group_threads(messages)
    status_counts = {"OPEN": 0, "ACKNOWLEDGED": 0, "RESOLVED": 0, "ESCALATED": 0}
    open_by_to: dict[str, int] = {}
    open_count = 0
    for msgs in threads.values():
        ordered = sorted(msgs, key=_message_sort_key)
        status = derive_thread_status(ordered)
        status_counts[status] = status_counts.get(status, 0) + 1
        if status != "RESOLVED":
            open_count += 1
            last_dst = ordered[-1].get("to") if isinstance(ordered[-1].get("to"), dict) else {}
            dest = str(last_dst.get("id") or "unknown")
            open_by_to[dest] = open_by_to.get(dest, 0) + 1
    return {
        "total_threads": len(threads),
        "total_messages": len(messages),
        "open": open_count,
        "resolved": status_counts.get("RESOLVED", 0),
        "escalated": status_counts.get("ESCALATED", 0),
        "status_counts": status_counts,
        "open_by_to": open_by_to,
        "errors": errors,
    }


def _read_json_file(path: Path) -> tuple[dict | None, str | None]:
    try:
        if not path.exists():
            return None, f"File not found: {path}"
        if path.is_symlink():
            return None, f"Refusing symlink file: {path}"
        if path.stat().st_size > MAX_FILE_BYTES:
            return None, f"File exceeds {MAX_FILE_BYTES} bytes: {path}"
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"Invalid JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"JSON root must be an object: {path}"
    return data, None


def _print_rejections(errors: list[str]) -> None:
    print("[FAIL] Handoff rejected:")
    for error in errors:
        print(f"  - {error}")


def _cmd_emit(args: argparse.Namespace) -> int:
    draft, err = _read_json_file(Path(args.file))
    if err or draft is None:
        print(f"[FAIL] {err}")
        return 1
    manifest, errors = emit_handoff(draft)
    if errors or manifest is None:
        _print_rejections(errors)
        return 1
    print(f"[OK] Emitted handoff {manifest['id']} -> docs/handoffs/{manifest['id']}.json")
    return 0


def _cmd_reply(args: argparse.Namespace) -> int:
    manifests, _ = load_handoffs()
    target = next((m for m in manifests if m.get("id") == args.handoff_id), None)
    if target is None:
        print(f"[FAIL] Target handoff not found: {args.handoff_id}")
        return 1
    extra: dict = {}
    if args.file:
        loaded, err = _read_json_file(Path(args.file))
        if err or loaded is None:
            print(f"[FAIL] {err}")
            return 1
        extra = loaded
    if args.task_id:
        extra["task_id"] = args.task_id

    from_actor = None
    if args.from_kind or args.from_id:
        from_actor = dict(target.get("to") or {})
        if args.from_kind:
            from_actor["kind"] = args.from_kind
        if args.from_id:
            from_actor["id"] = args.from_id
    to_actor = None
    if args.to_kind or args.to_id:
        to_actor = dict(target.get("from") or {})
        if args.to_kind:
            to_actor["kind"] = args.to_kind
        if args.to_id:
            to_actor["id"] = args.to_id

    manifest, errors = emit_reply(
        args.handoff_id,
        args.outcome,
        args.summary,
        gate=args.gate,
        from_actor=from_actor,
        to_actor=to_actor,
        artifacts=args.artifact,
        extra=extra,
    )
    if errors or manifest is None:
        _print_rejections(errors)
        return 1
    print(f"[OK] Emitted reply {manifest['id']} (thread {manifest['thread_id']}) -> docs/handoffs/{manifest['id']}.json")
    return 0


def _cmd_inbox(args: argparse.Namespace) -> int:
    items = inbox_handoffs(args.to, include_answered=args.all)
    if args.json:
        print(json.dumps(items, indent=2))
        return 0
    if not items:
        print(f"[INFO] No handoffs for {args.to}.")
        return 0
    for item in items:
        parts = [
            f"{item['id']} [{item['thread_status']}]",
            f"from={item['from']}",
            f"gate={item['gate']}",
            f"outcome={item['outcome']}",
        ]
        if item.get("task_id"):
            parts.append(f"task={item['task_id']}")
        print(" - " + " | ".join(parts))
        print(f"   {item['summary']}")
    return 0


def _cmd_thread(args: argparse.Namespace) -> int:
    result = get_thread(args.handoff_id)
    print(json.dumps(result, indent=2))
    return 1 if "error" in result else 0


def _cmd_list(args: argparse.Namespace) -> int:
    items = list_handoffs(open_only=args.open)
    if args.json:
        print(json.dumps(items, indent=2))
        return 0
    if not items:
        print("[INFO] No handoff threads found.")
        return 0
    for item in items:
        print(
            f" - {item['id']} [{item['thread_status']}] from={item['from']} to={item['current_to']} "
            f"gate={item['gate']} outcome={item['outcome']} messages={item['message_count']}"
        )
        print(f"   {item['summary']}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    count = 0
    errors: list[str] = []
    if not args.paths:
        count, errors = validate_handoffs_dir()
    else:
        for raw in args.paths:
            path = Path(raw)
            if path.is_dir():
                dir_count, dir_errors = validate_handoffs_dir(path)
                count += dir_count
                errors.extend(dir_errors)
            elif path.exists():
                count += 1
                errors.extend(validate_manifest_file(path))
            else:
                errors.append(f"Path not found: {raw}")
    if errors:
        print(f"[FAIL] Handoff validation failed ({len(errors)} error(s)):")
        for error in errors:
            print(f"  - {error}")
        return 1
    print(f"[OK] Handoff manifests valid: {count} file(s) checked.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="handoff_bus.py",
        description="Agent Handoff Contract v1 (AHC-1) bus for cross-skill / cross-agent communication.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    emit_p = sub.add_parser("emit", help="Validate a manifest draft and write docs/handoffs/HO-YYYYMMDD-NNNN.json.")
    emit_p.add_argument("--file", required=True, help="Path to draft JSON manifest.")
    emit_p.set_defaults(func=_cmd_emit)

    reply_p = sub.add_parser("reply", help="Create a response manifest linked by reply_to/thread_id.")
    reply_p.add_argument("handoff_id", help="Target handoff ID to reply to.")
    reply_p.add_argument("--outcome", required=True, help="Response outcome (e.g. ACKNOWLEDGED, RESOLVED, ESCALATED).")
    reply_p.add_argument("--summary", required=True, help="Short response summary.")
    reply_p.add_argument("--gate", choices=sorted(VALID_GATES), default="ALLOW", help="Routing gate for the reply.")
    reply_p.add_argument("--file", help="Optional JSON file with extra fields (findings, actions, artifacts).")
    reply_p.add_argument("--artifact", action="append", default=[], help="Artifact path to attach (repeatable).")
    reply_p.add_argument("--from-kind", choices=sorted(VALID_KINDS), help="Override reply sender kind.")
    reply_p.add_argument("--from-id", help="Override reply sender id.")
    reply_p.add_argument("--to-kind", choices=sorted(VALID_KINDS), help="Override reply recipient kind.")
    reply_p.add_argument("--to-id", help="Override reply recipient id.")
    reply_p.add_argument("--task-id", help="Override linked TASK-ID.")
    reply_p.set_defaults(func=_cmd_reply)

    inbox_p = sub.add_parser("inbox", help="List handoffs addressed to a skill/agent.")
    inbox_p.add_argument("--to", required=True, help="Recipient skill/agent ID.")
    inbox_p.add_argument("--all", action="store_true", help="Include already answered messages.")
    inbox_p.add_argument("--json", action="store_true", help="Print JSON output.")
    inbox_p.set_defaults(func=_cmd_inbox)

    thread_p = sub.add_parser("thread", help="Print full thread and derived status as JSON.")
    thread_p.add_argument("handoff_id", help="Handoff ID or thread ID.")
    thread_p.set_defaults(func=_cmd_thread)

    list_p = sub.add_parser("list", help="List handoff threads.")
    list_p.add_argument("--open", action="store_true", help="Only non-resolved threads.")
    list_p.add_argument("--json", action="store_true", help="Print JSON output.")
    list_p.set_defaults(func=_cmd_list)

    validate_p = sub.add_parser("validate", help="Validate manifests, artifacts, tasks, and secrets.")
    validate_p.add_argument("paths", nargs="*", help="Optional directory or JSON file paths (default: docs/handoffs/).")
    validate_p.set_defaults(func=_cmd_validate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

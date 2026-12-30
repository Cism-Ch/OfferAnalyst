#!/usr/bin/env python3
"""
RSI Modular Memory Resolution and Audit Engine
- Targeted contextual indexing and loading of sub-playbooks (.agents/rules/modules/)
- Anti-bloat verification (< 80 lines per sub-module)
- Fully generic and reusable across projects
"""

import sys
import os
import re
import json
import hashlib
import subprocess
import argparse
from datetime import datetime, timezone
from pathlib import Path

# UTF-8 for Windows console
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

ROOT_DIR = Path(__file__).resolve().parent.parent
MODULES_DIR = ROOT_DIR / ".agents" / "rules" / "modules"
SPECIALIST_CATALOG_FILE = ROOT_DIR / ".agents" / "prompts" / "rsi_specialist.md"
TRAJECTORY_FILE = ROOT_DIR / "evals" / "logs" / "trajectory_latest.json"
ACTIVE_SESSION_FILE = ROOT_DIR / ".agents" / "telemetry" / "active_session.json"
CANDIDATES_FILE = ROOT_DIR / ".agents" / "telemetry" / "learning_candidates.json"
MEMORY_JOURNAL_SCRIPT = ROOT_DIR / "evals" / "memory_journal.py"
MAX_LINES_PER_MODULE = 80
MAX_LINES_PER_PERSONA = 40
MAX_PROMOTION_ATTEMPTS = 3
GLOBAL_SCOPE_MODULES = {"system_core.md", "security_auth.md"}
WEAKENING_PATTERN_RE = re.compile(
    r"(?i)\b(disable|skip|bypass|ignore|weaken|remove|suppress)\s+"
    r"(tests?|validators?|assertions?|security|audits?|gates?|checks?|lint)\b"
)
CANDIDATE_STATUSES = (
    "CANDIDATE",
    "APPROVED",
    "PROBATION",
    "PROVEN",
    "RETIRED",
    "SUPERSEDED",
    "BLOCKED",
)
VALID_CANDIDATE_KINDS = ("LESSON", "FINDING", "DECISION")
RULE_ID_PATTERN = re.compile(r"\[(R-[A-Z0-9\-]+)\]")
RULE_LINE_RE = re.compile(r"^\s*-\s*(?:\*\*)?\[(R-[A-Z0-9\-]+)\](?:\*\*)?\s*(.+)$")
TRIGGER_COMMENT_RE = re.compile(r"<!--\s*triggers:\s*(.+?)\s*-->", re.IGNORECASE)
PERSONA_BLOCK_RE = re.compile(
    r"<!--\s*PERSONA:([a-zA-Z0-9_\-]+):START\s*-->(.*?)<!--\s*PERSONA:\1:END\s*-->",
    re.DOTALL,
)

MODULE_TRIGGERS = {
    "db.md": ["prisma", "schema", "model", "migration", "database", "sql", "mongo", "db", "drizzle"],
    "api_backend.md": ["actions", "route", "api", "controller", "service", "handler", "server", "redis", "queue"],
    "ui_frontend.md": ["component", "components", "page", "layout", "view", "css", "tailwind", "tsx", "jsx", "styles"],
    "security_auth.md": ["auth", "session", "crypto", "token", "jwt", "permission", "security", "hash", "secret"],
    "integration_ai.md": ["ai", "llm", "agent", "prompt", "openai", "gemini", "anthropic", "openrouter", "rag"],
    "pattern_recognition.md": ["pattern", "architecture", "core", "utils", "lib", "helper", "config", "eval"]
}

KNOWN_ERROR_PATTERNS = [
    (
        re.compile(r"Non-ASCII / Emoji Character|UnicodeEncodeError|charmap", re.IGNORECASE),
        "[CORE-ASCII] ASCII & Emoji Hygiene Violation",
        "Strip all emojis, smart quotes, em-dashes, and Unicode arrows (>127) from evals/**/*.py scripts and CLI output."
    ),
    (
        re.compile(r"LIMIT EXCEEDED|exceed the maximum allowed line count", re.IGNORECASE),
        "[CORE-MEM-80L] Module or Persona Line Ceiling Exceeded",
        "Synthesize redundant rules without losing specificity, or split the module into finer domain files with <!-- triggers: ... -->."
    ),
    (
        re.compile(r"Errno 2.*No such file or directory.*python", re.IGNORECASE),
        "[R-PAT-03] Subprocess Shell Quoting Mismatch on Unix/CI",
        "Pass tokenized command lists [sys.executable, str(script_path), '--flag'] to subprocess.run with shell=False."
    ),
    (
        re.compile(r"potential secret leak|Hardcoded Auth Secret|Private Key", re.IGNORECASE),
        "[R-SEC-02] Exposed Secret or Credential in Source",
        "Move the credential immediately to .env (git-ignored) and reference it via validated server environment variables."
    ),
    (
        re.compile(r"Operational Anti-Pattern|PrismaClient|NEXT_PUBLIC_|VITE_", re.IGNORECASE),
        "[R-PAT-04] Operational Security or Singleton Violation",
        "Remove secret keys from public frontend env vars and instantiate ORM clients strictly inside a dedicated singleton file."
    ),
    (
        re.compile(r"TS\d{4}:|error TS|Type '.*' is not assignable", re.IGNORECASE),
        "[CORE-STRICT-TS] Strict TypeScript Type Mismatch",
        "Align explicit return types and validate external payloads with Zod before passing to typed functions."
    )
]


def discover_module_triggers(modules_dir: Path | None = None) -> dict[str, list[str]]:
    """Auto-discovers all *.md modules and their triggers (inline <!-- triggers: --> + defaults + filename tokens)."""
    target_dir = modules_dir or MODULES_DIR
    discovered: dict[str, list[str]] = {}
    if not target_dir.exists():
        return dict(MODULE_TRIGGERS)

    for mod in sorted(target_dir.glob("*.md")):
        triggers: list[str] = []
        try:
            head_lines = mod.read_text(encoding="utf-8", errors="ignore").splitlines()[:8]
            for ln in head_lines:
                m = TRIGGER_COMMENT_RE.search(ln)
                if m:
                    for raw_kw in m.group(1).split(","):
                        kw = raw_kw.strip().lower()
                        if kw and kw not in triggers:
                            triggers.append(kw)
                    break
        except Exception:
            pass

        if not triggers and mod.name in MODULE_TRIGGERS:
            triggers.extend(MODULE_TRIGGERS[mod.name])

        for tok in re.split(r"[_\-\s]+", mod.stem.lower()):
            if len(tok) >= 2 and tok not in triggers:
                triggers.append(tok)

        discovered[mod.name] = triggers
    return discovered


def compute_next_rule_ids(modules_dir: Path | None = None) -> dict[str, str]:
    """Computes the next available [R-XXX-NN] rule identifier for every module."""
    target_dir = modules_dir or MODULES_DIR
    next_ids: dict[str, str] = {}
    if not target_dir.exists():
        return next_ids

    for mod in sorted(target_dir.glob("*.md")):
        prefix_counts: dict[str, int] = {}
        max_num = 0
        try:
            for ln in mod.read_text(encoding="utf-8", errors="ignore").splitlines():
                for rid in RULE_ID_PATTERN.findall(ln):
                    m = re.match(r"^(R-[A-Z0-9]+)-(\d+)$", rid)
                    if m:
                        pref, num = m.group(1), int(m.group(2))
                        prefix_counts[pref] = prefix_counts.get(pref, 0) + 1
                        if num > max_num:
                            max_num = num
        except Exception:
            pass

        if prefix_counts:
            best_prefix = max(prefix_counts.items(), key=lambda kv: kv[1])[0]
        else:
            stem_tok = re.sub(r"[^A-Z0-9]", "", mod.stem.split("_")[0].upper())[:6] or "MOD"
            best_prefix = f"R-{stem_tok}"
        next_ids[mod.name] = f"[{best_prefix}-{max_num + 1:02d}]"
    return next_ids

def parse_specialist_personas(catalog_path: Path | None = None) -> tuple[str, dict[str, str]]:
    """Parses CORE and tagged PERSONA blocks from .agents/prompts/rsi_specialist.md."""
    target = catalog_path or SPECIALIST_CATALOG_FILE
    if not target.exists():
        return "", {}
    text = target.read_text(encoding="utf-8", errors="ignore")
    core = ""
    personas: dict[str, str] = {}
    for match in PERSONA_BLOCK_RE.finditer(text):
        key = match.group(1).strip().lower()
        body = match.group(2).strip()
        if key == "core":
            core = body
        else:
            personas[key] = body
    return core, personas

def resolve_persona(persona_name: str, catalog_path: Path | None = None) -> tuple[bool, str]:
    """Extracts CORE + requested specialist persona block without loading unrelated personas."""
    core, personas = parse_specialist_personas(catalog_path)
    if not personas:
        return False, "[WARN] Specialist catalog not found or contains 0 tagged personas."
    key = persona_name.strip().lower()
    if key not in personas:
        avail = ", ".join(sorted(personas.keys()))
        return False, f"[FAIL] Unknown persona '{persona_name}'. Available personas: {avail}"
    parts = [f"[RSI Specialist Persona: {key}]"]
    if core:
        parts.append("\n" + core)
    parts.append("\n" + personas[key])
    return True, "\n".join(parts)

def list_personas(catalog_path: Path | None = None) -> list[str]:
    """Prints available specialist personas with non-empty line counts."""
    _, personas = parse_specialist_personas(catalog_path)
    if not personas:
        print("[INFO] No specialist personas configured in .agents/prompts/rsi_specialist.md.")
        return []
    print(f"[RSI Specialist Catalog] {len(personas)} available persona(s):")
    for name in sorted(personas.keys()):
        lines = len([ln for ln in personas[name].splitlines() if ln.strip()])
        print(f"  - {name} ({lines}/{MAX_LINES_PER_PERSONA} lines) -> python evals/memory_engine.py --persona {name}")
    return sorted(personas.keys())

def audit_memory_modules(modules_dir: Path | None = None, catalog_path: Path | None = None) -> bool:
    """Verifies module (<80L), specialist persona (<40L), and duplicate rule ID integrity."""
    has_violation = False
    target_modules_dir = modules_dir or MODULES_DIR
    target_catalog = catalog_path or SPECIALIST_CATALOG_FILE

    if not target_modules_dir.exists():
        print(f"[WARN] [RSI Memory Audit] Modules directory not found at {target_modules_dir}")
    else:
        modules = sorted(target_modules_dir.glob("*.md"))
        if not modules:
            print("[INFO] [RSI Memory Audit] No modules found.")
        else:
            print(f"[RSI Memory Audit] {len(modules)} modules detected.")
            seen_rule_ids: dict[str, str] = {}
            for mod in modules:
                try:
                    content = mod.read_text(encoding="utf-8")
                    line_count = len([line for line in content.splitlines() if line.strip()])
                    if line_count > MAX_LINES_PER_MODULE:
                        print(f"  [FAIL] {mod.name}: {line_count}/{MAX_LINES_PER_MODULE} lines (LIMIT EXCEEDED!)")
                        has_violation = True
                    else:
                        print(f"  [OK] {mod.name}: {line_count}/{MAX_LINES_PER_MODULE} lines")
                    for ln in content.splitlines():
                        m_rule = RULE_LINE_RE.match(ln)
                        if m_rule:
                            rid = m_rule.group(1)
                            if rid in seen_rule_ids:
                                print(f"  [FAIL] Duplicate rule ID [{rid}] in {mod.name} (already defined in {seen_rule_ids[rid]})")
                                has_violation = True
                            else:
                                seen_rule_ids[rid] = mod.name
                except Exception as e:
                    print(f"  [WARN] Error reading {mod.name}: {e}")

    if target_catalog.exists():
        core, personas = parse_specialist_personas(target_catalog)
        print(f"[RSI Specialist Audit] {len(personas)} persona block(s) detected in rsi_specialist.md.")
        if core:
            core_lines = len([ln for ln in core.splitlines() if ln.strip()])
            if core_lines > MAX_LINES_PER_PERSONA:
                print(f"  [FAIL] persona:CORE: {core_lines}/{MAX_LINES_PER_PERSONA} lines (LIMIT EXCEEDED!)")
                has_violation = True
            else:
                print(f"  [OK] persona:CORE: {core_lines}/{MAX_LINES_PER_PERSONA} lines")
        for name, body in sorted(personas.items()):
            p_lines = len([ln for ln in body.splitlines() if ln.strip()])
            if p_lines > MAX_LINES_PER_PERSONA:
                print(f"  [FAIL] persona:{name}: {p_lines}/{MAX_LINES_PER_PERSONA} lines (LIMIT EXCEEDED!)")
                has_violation = True
            else:
                print(f"  [OK] persona:{name}: {p_lines}/{MAX_LINES_PER_PERSONA} lines")

    if has_violation:
        print("\n[FAIL] Memory audit failed (line ceiling or duplicate rule ID violation).")
        return False
    else:
        print("\n[OK] All modules and specialist personas comply with strict compactness and unique-ID limits!")
        return True

def load_active_session() -> dict:
    """Loads ephemeral session state from .agents/telemetry/active_session.json."""
    if not ACTIVE_SESSION_FILE.exists():
        return {}
    try:
        data = json.loads(ACTIVE_SESSION_FILE.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def save_active_session(session: dict) -> None:
    """Persists ephemeral session state atomically to .agents/telemetry/active_session.json."""
    try:
        ACTIVE_SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = ACTIVE_SESSION_FILE.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(session, indent=2), encoding="utf-8")
        os.replace(tmp_path, ACTIVE_SESSION_FILE)
    except Exception:
        pass

def resolve_context(files: list[str], modules_dir: Path | None = None) -> str:
    """Determines which modules to load based on input file paths and tracks injected rule IDs."""
    target_modules_dir = modules_dir or MODULES_DIR
    triggers_map = discover_module_triggers(target_modules_dir)
    matched_modules = set()
    normalized_files = []
    for f in files:
        norm = f.replace("\\", "/")
        normalized_files.append(norm)
        f_lower = norm.lower()
        for mod, keywords in triggers_map.items():
            if any(k in f_lower for k in keywords):
                matched_modules.add(mod)

    sorted_modules = sorted(matched_modules)
    injected_rule_ids = []
    output = ["[RSI Dynamic Memory Injection]"]

    for mod in sorted_modules:
        mod_path = target_modules_dir / mod
        if mod_path.exists():
            mod_text = mod_path.read_text(encoding="utf-8").strip()
            output.append(f"\n--- [Module: {mod}] ---")
            output.append(mod_text)
            for rid in RULE_ID_PATTERN.findall(mod_text):
                if rid not in injected_rule_ids:
                    injected_rule_ids.append(rid)

    # Persist injection trace into active_session.json (only when using default workspace dir)
    if modules_dir is None:
        sess = load_active_session()
        if not sess.get("session_started_at"):
            sess["session_started_at"] = datetime.now(timezone.utc).isoformat()
        sess["target_files_queried"] = list(dict.fromkeys(sess.get("target_files_queried", []) + normalized_files))
        sess["injected_modules"] = list(dict.fromkeys(sess.get("injected_modules", []) + sorted_modules))
        sess["injected_rule_ids"] = list(dict.fromkeys(sess.get("injected_rule_ids", []) + injected_rule_ids))
        if "last_diagnosis_matches" not in sess:
            sess["last_diagnosis_matches"] = []
        save_active_session(sess)

    if not matched_modules:
        return "[INFO] No specific sub-playbook required for these files. Refer to fullstack_playbook.md if needed."

    return "\n".join(output)


def _match_project_rules(error_log: str, modules_dir: Path | None = None, limit: int = 2) -> list[tuple[str, str, str]]:
    """Lightweight keyword fallback matching unclassified errors against actual project rules in modules/*.md."""
    target_dir = modules_dir or MODULES_DIR
    if not target_dir.exists() or not error_log.strip():
        return []
    stop_words = {"this", "that", "with", "from", "into", "never", "always", "file", "line", "error", "failed", "check"}
    err_tokens = {w for w in re.findall(r"[a-z0-9_]{4,}", error_log.lower()) if w not in stop_words}
    if not err_tokens:
        return []
    scored: list[tuple[int, str, str, str]] = []
    for mod in sorted(target_dir.glob("*.md")):
        try:
            for ln in mod.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = RULE_LINE_RE.match(ln)
                if not m:
                    continue
                rid, text = m.group(1), m.group(2).strip()
                rule_tokens = {w for w in re.findall(r"[a-z0-9_]{4,}", text.lower()) if w not in stop_words}
                overlap = len(err_tokens & rule_tokens)
                if overlap >= 2:
                    scored.append((overlap, mod.name, rid, text))
        except Exception:
            continue
    scored.sort(key=lambda item: -item[0])
    return [(mod_name, rid, text) for _, mod_name, rid, text in scored[:limit]]


def propose_learning_candidates(modules_dir: Path | None = None, session_file: Path | None = None) -> str:
    """Outputs a compact (<15 lines) Phase 3 briefing: resolved failures + next available rule IDs."""
    sess_path = session_file or ACTIVE_SESSION_FILE
    sess = {}
    if sess_path.exists():
        try:
            raw = json.loads(sess_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw, dict):
                sess = raw
        except Exception:
            sess = {}

    resolved = list(sess.get("last_resolved_failures") or sess.get("pending_failures") or [])
    next_ids = compute_next_rule_ids(modules_dir)
    lines = ["=== [RSI LEARNING PROPOSAL BRIEF] ==="]
    if resolved:
        lines.append(f"1. Resolved Failures ({len(resolved)}):")
        for item in resolved[:3]:
            step = item.get("step", "unknown")
            excerpt = str(item.get("error_excerpt", ""))[:95]
            lines.append(f"   - [{step}] {excerpt}")
    else:
        lines.append("1. Resolved Failures : [OK] None pending from recent FAIL -> PASS recovery.")

    if next_ids:
        id_summary = ", ".join(f"{k} -> {v}" for k, v in sorted(next_ids.items()))
        lines.append(f"2. Next Rule IDs     : {id_summary}")
    lines.append("3. Next Action       : Load 'python evals/memory_engine.py --persona meta' ONLY if a recurring/structural lesson applies.")
    lines.append("   (Prefer deterministic linters/tests over prose; skip if one-off typo.)")
    return "\n".join(lines)

def diagnose_trajectory() -> bool:
    """Fast-fail reflex: matches recent failure logs against known error signatures in <10ms."""
    if not TRAJECTORY_FILE.exists():
        print("[INFO] [RSI Pattern Diagnosis] No trajectory log found at evals/logs/trajectory_latest.json.")
        return True

    try:
        data = json.loads(TRAJECTORY_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[WARN] [RSI Pattern Diagnosis] Could not parse trajectory file: {e}")
        return False

    failed_steps = data.get("failed_steps", [])
    sess = load_active_session()
    if not sess.get("session_started_at"):
        sess["session_started_at"] = datetime.now(timezone.utc).isoformat()

    if not failed_steps:
        print("[OK] [RSI Pattern Diagnosis] Last trajectory status is PASS (0 failed steps).")
        sess["last_diagnosis_matches"] = []
        save_active_session(sess)
        return True

    print(f"[RSI Pattern Diagnosis] Analyzing {len(failed_steps)} failed step(s)...")
    matched_any = False
    diag_matches = []
    for step_info in failed_steps:
        step_name = step_info.get("step", "unknown")
        error_log = step_info.get("error_log", "")
        print(f"\n  -> Step Failed: [{step_name}]")
        step_matched = False
        for pattern, rule_label, fix in KNOWN_ERROR_PATTERNS:
            if pattern.search(error_log):
                print(f"     [MATCH] {rule_label}")
                print(f"     [FIX]   {fix}")
                step_matched = True
                matched_any = True
                matched_rids = RULE_ID_PATTERN.findall(rule_label)
                diag_matches.append({
                    "step": step_name,
                    "rule_ids": matched_rids,
                    "label": rule_label,
                    "fix": fix
                })
        if not step_matched:
            project_hints = _match_project_rules(error_log)
            if project_hints:
                for mod_name, rid, rule_text in project_hints:
                    print(f"     [PROJECT-RULE-HINT] [{rid}] ({mod_name}): {rule_text[:110]}")
                    diag_matches.append({
                        "step": step_name,
                        "rule_ids": [rid],
                        "label": f"[{rid}] ({mod_name})",
                        "fix": rule_text[:140]
                    })
                matched_any = True
            else:
                snippet = error_log.strip().splitlines()[0] if error_log.strip() else "Empty error log"
                print(f"     [UNCLASSIFIED] Escalate to System 2 reasoning. Log sample: {snippet[:90]}")
                diag_matches.append({
                    "step": step_name,
                    "rule_ids": [],
                    "label": "UNCLASSIFIED",
                    "fix": "Escalate to System 2 architectural reasoning."
                })

    sess["last_diagnosis_matches"] = diag_matches
    if "target_files_queried" not in sess:
        sess["target_files_queried"] = []
    if "injected_modules" not in sess:
        sess["injected_modules"] = []
    if "injected_rule_ids" not in sess:
        sess["injected_rule_ids"] = []
    save_active_session(sess)

    return matched_any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_candidates(candidates_file: Path | None = None) -> list[dict]:
    """Loads structured learning candidates from the local ledger."""
    path = candidates_file or CANDIDATES_FILE
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        if isinstance(raw, dict) and isinstance(raw.get("candidates"), list):
            return [c for c in raw["candidates"] if isinstance(c, dict)]
        if isinstance(raw, list):
            return [c for c in raw if isinstance(c, dict)]
    except Exception:
        pass
    return []


def _save_candidates(candidates: list[dict], candidates_file: Path | None = None) -> None:
    """Persists learning candidates atomically."""
    path = candidates_file or CANDIDATES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": "1.0", "updated_at": _utc_now_iso(), "candidates": candidates}
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _norm_tokens(text: str) -> set[str]:
    stop = {"this", "that", "with", "from", "into", "never", "always", "file", "line", "rule", "check"}
    return {w for w in re.findall(r"[a-z0-9_]{4,}", text.lower()) if w not in stop}


def _infer_target_module(text: str, modules_dir: Path | None = None) -> str:
    """Infers the best matching .agents/rules/modules/*.md file for a candidate lesson."""
    triggers = discover_module_triggers(modules_dir)
    low = text.lower()
    best_mod = "pattern_recognition.md"
    best_score = 0
    for mod_name, kws in triggers.items():
        if mod_name == "rsi_autocap.md":
            continue
        score = sum(1 for kw in kws if kw in low)
        if score > best_score:
            best_score = score
            best_mod = mod_name
    if modules_dir is not None and not (modules_dir / best_mod).exists():
        mods = sorted(m.name for m in modules_dir.glob("*.md"))
        if mods:
            return mods[0]
    return best_mod


def _is_weakening_rule(title: str, rule_text: str) -> bool:
    """Rejects candidate rules that propose disabling/bypassing tests, validators, or security."""
    return bool(WEAKENING_PATTERN_RE.search(f"{title} {rule_text}"))


def _classify_scope(target_module: str, rule_text: str, requested_scope: str | None = None) -> str:
    if requested_scope in ("local", "global"):
        if target_module in GLOBAL_SCOPE_MODULES or "system_core" in rule_text.lower() or "agents.md" in rule_text.lower():
            return "global"
        return requested_scope
    if target_module in GLOBAL_SCOPE_MODULES:
        return "global"
    if any(tok in rule_text.lower() for tok in ("system_core", "agents.md", "global invariant", "all projects")):
        return "global"
    return "local"


def _next_candidate_id(candidates: list[dict]) -> str:
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    prefix = f"CAND-{day}-"
    max_seq = 0
    for item in candidates:
        cid = str(item.get("id", ""))
        if cid.startswith(prefix):
            tail = cid[len(prefix):]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:03d}"


def _find_duplicate_rule(title: str, rule_text: str, modules_dir: Path | None = None) -> tuple[str, str] | None:
    """Returns (module_name, rule_id) when an existing rule strongly overlaps the candidate."""
    target_dir = modules_dir or MODULES_DIR
    if not target_dir.exists():
        return None
    cand_tokens = _norm_tokens(f"{title} {rule_text}")
    if len(cand_tokens) < 3:
        return None
    for mod in sorted(target_dir.glob("*.md")):
        try:
            for ln in mod.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = RULE_LINE_RE.match(ln)
                if not m:
                    continue
                rid, existing = m.group(1), m.group(2)
                ex_tokens = _norm_tokens(existing)
                if not ex_tokens:
                    continue
                overlap = len(cand_tokens & ex_tokens)
                ratio = overlap / max(1, min(len(cand_tokens), len(ex_tokens)))
                if overlap >= 4 and ratio >= 0.75:
                    return mod.name, rid
        except Exception:
            continue
    return None


def _next_rule_id_for_module(module_name: str, candidates: list[dict], modules_dir: Path | None = None) -> str:
    next_map = compute_next_rule_ids(modules_dir)
    base_bracketed = next_map.get(module_name, "[R-MOD-01]")
    base = base_bracketed.strip("[]")
    m = re.match(r"^(R-[A-Z0-9]+)-(\d+)$", base)
    if not m:
        return base
    prefix, num = m.group(1), int(m.group(2))
    used = {
        str(c.get("rule_id", "")).strip("[]")
        for c in candidates
        if c.get("target_module") == module_name and c.get("status") not in ("RETIRED", "SUPERSEDED", "BLOCKED")
    }
    while f"{prefix}-{num:02d}" in used:
        num += 1
    return f"{prefix}-{num:02d}"


def _append_journal_event(kind: str, title: str, summary: str, rationale: str, tags: list[str]) -> bool:
    """Appends a validated event via evals/memory_journal.py when available."""
    if not MEMORY_JOURNAL_SCRIPT.exists():
        return False
    event_type = kind if kind in ("LESSON", "FINDING", "DECISION", "TELEMETRY") else "LESSON"
    cmd = [
        sys.executable,
        str(MEMORY_JOURNAL_SCRIPT),
        "add",
        "--type",
        event_type,
        "--title",
        title[:180],
        "--summary",
        summary[:500],
        "--rationale",
        rationale[:1000],
        "--tags",
        ",".join(tags),
        "--confidence",
        "MEDIUM",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
        return proc.returncode == 0
    except Exception:
        return False


def _redact_gate_value(text: str) -> str:
    """Redacts credential-like values from gate evidence before storing ledger metadata."""
    redacted = re.sub(
        r"(?i)(sk-[a-zA-Z0-9]{12,}|ghp_[a-zA-Z0-9]{12,}|xox[baprs]-[a-zA-Z0-9-]{10,}|AKIA[0-9A-Z]{12,})",
        "[REDACTED]",
        text,
    )
    redacted = re.sub(
        r"(?i)(?:postgres(?:ql)?|mysql|mongodb\+srv)://[^\s@]+@[^\s]+",
        "[REDACTED_URI]",
        redacted,
    )
    return redacted


def _normalize_gate_document(data: object, source_path: Path) -> list[dict]:
    """Normalizes AHC-1 sidecars and direct gate JSON reports into finding records."""
    if isinstance(data, list):
        data = {"findings": data}
    if not isinstance(data, dict):
        return []

    skill = str(data.get("skill") or data.get("source") or source_path.stem)
    handoff = data.get("handoff") if isinstance(data.get("handoff"), dict) else {}
    target = str(data.get("target") or handoff.get("summary", "") or "")
    gate = str(data.get("gate") or handoff.get("gate") or ("PASS" if data.get("passed") is True else "UNKNOWN"))
    outcome = str(data.get("outcome") or handoff.get("outcome") or data.get("verdict") or "")

    raw_findings: list = []
    if isinstance(handoff.get("findings"), list):
        raw_findings = list(handoff["findings"])
    elif isinstance(data.get("findings"), list):
        raw_findings = list(data["findings"])
    elif isinstance(data.get("checks"), dict):
        for name, check in data["checks"].items():
            if not isinstance(check, dict):
                continue
            status = str(check.get("status", "")).upper()
            if status in ("FAIL", "WARN", "ERROR"):
                raw_findings.append({
                    "ref": name,
                    "severity": "high" if status in ("FAIL", "ERROR") else "medium",
                    "status": status.lower(),
                    "evidence": str(check.get("message", "")),
                    "notes": str(check.get("message", "")),
                })

    normalized = []
    skill_label = re.sub(r"[-_]+", " ", skill).strip().title() or "Gate"
    for item in raw_findings:
        if not isinstance(item, dict):
            continue
        ref = str(
            item.get("ref")
            or item.get("path")
            or item.get("rule_id")
            or item.get("id")
            or item.get("check")
            or "gate-finding"
        ).strip()
        if item.get("path") and item.get("line") and ":" not in ref:
            ref = f"{ref}:{item['line']}"
        severity = str(item.get("severity") or "medium").strip().lower()
        status = str(item.get("status") or "open").strip().lower()
        evidence = _redact_gate_value(str(
            item.get("evidence")
            or item.get("detail")
            or item.get("message")
            or item.get("title")
            or item.get("notes")
            or ""
        ).strip())
        notes = _redact_gate_value(str(
            item.get("notes")
            or item.get("title")
            or item.get("remediation")
            or item.get("detail")
            or evidence
            or ref
        ).strip())
        detail = (notes or evidence or ref)[:220]
        title = f"{skill_label}: resolve {severity} finding at {ref}"[:140]
        rule_text = f"After {skill_label} reports '{ref}', verify remediation and prevent recurrence: {detail}."
        material = "|".join([skill.lower(), ref.lower(), severity, status, evidence.lower()])
        fingerprint = hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]
        normalized.append({
            "skill": skill,
            "skill_label": skill_label,
            "target": target,
            "gate": gate,
            "outcome": outcome,
            "ref": ref,
            "severity": severity,
            "status": status,
            "title": title,
            "rule_text": rule_text,
            "evidence": f"gate:{skill}:{ref}: {evidence[:160]}",
            "fingerprint": fingerprint,
        })
    return normalized


def ingest_gate_findings(
    sidecar_paths: list[Path | str],
    *,
    modules_dir: Path | None = None,
    candidates_file: Path | None = None,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Feeds reviewed gate findings into learning candidates with dedup and anti-weakening guard."""
    paths: list[Path] = []
    for raw in sidecar_paths:
        path = Path(raw)
        if path.is_dir():
            paths.extend(sorted(path.glob("*.json")))
        else:
            paths.append(path)

    if not paths:
        return False, "[FAIL] [RSI Gate Ingest] No sidecar or gate JSON files provided."

    candidates = _load_candidates(candidates_file)
    output = ["=== [RSI GATE FINDINGS INGEST] ==="]
    now = _utc_now_iso()
    had_block = False
    had_error = False
    processed_docs = 0
    captured = 0
    recurrences = 0
    duplicates = 0
    blocked = 0

    for path in paths:
        if not path.is_file():
            output.append(f"  [ERROR] Missing gate input: {path}")
            had_error = True
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            output.append(f"  [ERROR] Unreadable JSON {path.name}: {exc}")
            had_error = True
            continue
        processed_docs += 1
        findings = _normalize_gate_document(data, path)
        if not findings:
            output.append(f"  [INFO] {path.name}: 0 actionable findings.")
            continue

        for item in findings:
            if _is_weakening_rule(item["title"], item["rule_text"]):
                output.append(f"  [BLOCKED] Rejected weakening gate rule: {item['title']}")
                blocked += 1
                had_block = True
                continue

            existing_fp = next(
                (
                    c for c in candidates
                    if item["fingerprint"] in (c.get("source_fingerprints") or [])
                ),
                None,
            )
            if existing_fp:
                output.append(
                    f"  [DUPLICATE] {existing_fp['id']} already tracks fingerprint {item['fingerprint']} ({item['ref']})"
                )
                duplicates += 1
                continue

            norm_title = item["title"].strip().lower()
            existing_cand = next(
                (
                    c for c in candidates
                    if str(c.get("title", "")).strip().lower() == norm_title
                    and c.get("status") not in ("RETIRED", "SUPERSEDED")
                ),
                None,
            )
            if existing_cand:
                existing_cand["recurrence"] = int(existing_cand.get("recurrence", 1)) + 1
                existing_cand["updated_at"] = now
                fps = existing_cand.setdefault("source_fingerprints", [])
                if item["fingerprint"] not in fps:
                    fps.append(item["fingerprint"])
                evs = existing_cand.setdefault("evidence", [])
                if item["evidence"] not in evs:
                    evs.append(item["evidence"])
                if existing_cand.get("status") == "PROBATION":
                    existing_cand["recurred_since_apply"] = int(existing_cand.get("recurred_since_apply", 0)) + 1
                output.append(
                    f"  [RECURRENCE] {existing_cand['id']} bumped to recurrence={existing_cand['recurrence']} "
                    f"({existing_cand['status']})"
                )
                recurrences += 1
                continue

            module = _infer_target_module(f"{item['skill_label']} {item['ref']} {item['rule_text']}", modules_dir)
            cand_scope = _classify_scope(module, item["rule_text"], None)
            cand_id = _next_candidate_id(candidates)
            rule_id = _next_rule_id_for_module(module, candidates, modules_dir)
            record = {
                "id": cand_id,
                "created_at": now,
                "updated_at": now,
                "status": "CANDIDATE",
                "kind": "FINDING",
                "scope": cand_scope,
                "reversible": True,
                "automatable": True,
                "recurrence": 1,
                "attempts": 0,
                "evidence": [item["evidence"]],
                "title": item["title"],
                "rule_text": item["rule_text"],
                "rationale": (
                    f"Ingested from {item['skill_label']} gate output "
                    f"(gate={item['gate']}, outcome={item['outcome'] or 'n/a'})."
                ),
                "rejected_alternatives": ["Keep gate finding only in transient console output."],
                "target_module": module,
                "rule_id": rule_id,
                "hits_since_apply": 0,
                "recurred_since_apply": 0,
                "applied_at": None,
                "backup_text": None,
                "supersedes": None,
                "source": item["skill"],
                "source_fingerprints": [item["fingerprint"]],
            }
            candidates.append(record)
            captured += 1
            output.append(
                f"  [CAPTURED] {cand_id} -> [{rule_id}] ({module}, scope={cand_scope}, severity={item['severity']})"
            )

    if not dry_run and processed_docs > 0:
        _save_candidates(candidates, candidates_file)
    elif dry_run:
        output.append("  [DRY-RUN] No gate-ingestion ledger changes written.")

    output.append(
        f"Summary: docs={processed_docs} captured={captured} recurrences={recurrences} "
        f"duplicates={duplicates} blocked={blocked}"
    )
    return (not had_block and not had_error), "\n".join(output)


def _run_promotion_gates() -> tuple[bool, list[str]]:
    """Runs mandatory audit, full eval, and sprint-gate before promoting a rule."""
    logs: list[str] = []
    commands = [
        ("security_audit", [sys.executable, str(ROOT_DIR / "evals" / "security_audit.py")]),
        ("fullstack_eval", [sys.executable, str(ROOT_DIR / "evals" / "run_fullstack_eval.py")]),
        ("sprint_gate", [sys.executable, str(ROOT_DIR / "evals" / "rsi_orchestrator.py"), "--sprint-gate"]),
    ]
    for label, cmd in commands:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
            if proc.returncode != 0:
                logs.append(f"[FAIL] {label} exited {proc.returncode}")
                return False, logs
            logs.append(f"[OK] {label} passed")
        except Exception as exc:
            logs.append(f"[FAIL] {label} error: {exc}")
            return False, logs
    return True, logs


def capture_candidates(
    *,
    title: str | None = None,
    rule_text: str | None = None,
    module: str | None = None,
    kind: str = "LESSON",
    scope: str | None = None,
    evidence: list[str] | None = None,
    rationale: str = "",
    rejected: list[str] | None = None,
    automatable: bool = False,
    dry_run: bool = False,
    modules_dir: Path | None = None,
    session_file: Path | None = None,
    candidates_file: Path | None = None,
) -> tuple[bool, str]:
    """Captures explicit or session-derived learning candidates with dedup and anti-weakening checks."""
    candidates = _load_candidates(candidates_file)
    items_to_capture: list[dict] = []

    if title or rule_text:
        cand_title = (title or "Captured operational lesson").strip()
        cand_text = (rule_text or cand_title).strip()
        items_to_capture.append(
            {
                "title": cand_title,
                "rule_text": cand_text,
                "module": module or _infer_target_module(f"{cand_title} {cand_text}", modules_dir),
                "kind": kind.upper() if kind.upper() in VALID_CANDIDATE_KINDS else "LESSON",
                "scope": scope,
                "evidence": list(evidence or []),
                "rationale": rationale.strip() or "Captured explicitly via memory_engine.py --capture.",
                "rejected_alternatives": list(rejected or []),
                "automatable": bool(automatable),
            }
        )
    else:
        sess_path = session_file or ACTIVE_SESSION_FILE
        sess: dict = {}
        if sess_path.exists():
            try:
                raw = json.loads(sess_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, dict):
                    sess = raw
            except Exception:
                sess = {}
        resolved = list(sess.get("last_resolved_failures") or sess.get("pending_failures") or [])
        for entry in resolved:
            step = str(entry.get("step", "unknown"))
            excerpt = str(entry.get("error_excerpt", "")).strip()
            if not excerpt:
                continue
            cand_title = f"Prevent recurring {step} failure"
            cand_text = f"Verify guardrails for {step} before closure: {excerpt[:140]}"
            items_to_capture.append(
                {
                    "title": cand_title,
                    "rule_text": cand_text,
                    "module": module or _infer_target_module(f"{step} {excerpt}", modules_dir),
                    "kind": "FINDING",
                    "scope": scope,
                    "evidence": [f"session:{step}: {excerpt[:120]}"],
                    "rationale": "Harvested from FAIL -> PASS recovery in active_session.json.",
                    "rejected_alternatives": ["Keep fix undocumented in chat history only."],
                    "automatable": True,
                }
            )

    if not items_to_capture:
        return True, "[INFO] [RSI Capture] No explicit candidate or pending FAIL -> PASS recovery found."

    output: list[str] = ["=== [RSI LEARNING CAPTURE] ==="]
    had_block = False
    now = _utc_now_iso()

    for item in items_to_capture:
        if _is_weakening_rule(item["title"], item["rule_text"]):
            output.append(f"  [BLOCKED] Rejected rule weakening tests/validators/security: {item['title']}")
            had_block = True
            continue

        dup_rule = _find_duplicate_rule(item["title"], item["rule_text"], modules_dir)
        if dup_rule:
            output.append(f"  [DUPLICATE] Covered by existing rule [{dup_rule[1]}] in {dup_rule[0]}: {item['title']}")
            continue

        norm_title = item["title"].strip().lower()
        existing_cand = next(
            (
                c for c in candidates
                if str(c.get("title", "")).strip().lower() == norm_title
                and c.get("status") not in ("RETIRED", "SUPERSEDED")
            ),
            None,
        )
        if existing_cand:
            existing_cand["recurrence"] = int(existing_cand.get("recurrence", 1)) + 1
            existing_cand["updated_at"] = now
            for ev in item["evidence"]:
                if ev not in existing_cand.setdefault("evidence", []):
                    existing_cand["evidence"].append(ev)
            if existing_cand.get("status") == "PROBATION":
                existing_cand["recurred_since_apply"] = int(existing_cand.get("recurred_since_apply", 0)) + 1
            output.append(
                f"  [RECURRENCE] {existing_cand['id']} bumped to recurrence={existing_cand['recurrence']} ({existing_cand['status']})"
            )
            continue

        cand_scope = _classify_scope(item["module"], item["rule_text"], item.get("scope"))
        cand_id = _next_candidate_id(candidates)
        rule_id = _next_rule_id_for_module(item["module"], candidates, modules_dir)
        record = {
            "id": cand_id,
            "created_at": now,
            "updated_at": now,
            "status": "CANDIDATE",
            "kind": item["kind"],
            "scope": cand_scope,
            "reversible": True,
            "automatable": item["automatable"],
            "recurrence": 1,
            "attempts": 0,
            "evidence": item["evidence"],
            "title": item["title"],
            "rule_text": item["rule_text"],
            "rationale": item["rationale"],
            "rejected_alternatives": item["rejected_alternatives"],
            "target_module": item["module"],
            "rule_id": rule_id,
            "hits_since_apply": 0,
            "recurred_since_apply": 0,
            "applied_at": None,
            "backup_text": None,
            "supersedes": None,
        }
        candidates.append(record)
        output.append(
            f"  [CAPTURED] {cand_id} -> [{rule_id}] ({item['module']}, scope={cand_scope}, kind={item['kind']})"
        )

    if not dry_run:
        _save_candidates(candidates, candidates_file)
    else:
        output.append("  [DRY-RUN] No candidate ledger changes written.")

    return (not had_block), "\n".join(output)


def promote_candidates(
    *,
    review: bool = False,
    cand_id: str | None = None,
    approve: bool = False,
    reject: bool = False,
    verify_gates: bool = False,
    dry_run: bool = False,
    candidates_file: Path | None = None,
) -> tuple[bool, str]:
    """Reviews and promotes eligible candidates according to local vs global governance policy."""
    candidates = _load_candidates(candidates_file)
    if not candidates:
        return True, "[INFO] [RSI Promote] No learning candidates recorded yet."

    lines = ["=== [RSI LEARNING PROMOTION] ==="]
    if review:
        for c in candidates:
            lines.append(
                f"  - {c['id']} | {c['status']:10s} | scope={c.get('scope','local'):6s} "
                f"| rec={c.get('recurrence',1)} | att={c.get('attempts',0)} "
                f"| {c.get('target_module','?')} [{c.get('rule_id','?')}] : {c.get('title','')[:60]}"
            )
        if not (approve or reject or cand_id):
            return True, "\n".join(lines)

    now = _utc_now_iso()
    targets = [c for c in candidates if (cand_id is None or c.get("id") == cand_id)]
    if cand_id and not targets:
        return False, f"[FAIL] Candidate '{cand_id}' not found."

    gates_checked = False
    gates_ok = True
    gate_logs: list[str] = []

    for c in targets:
        if c.get("status") != "CANDIDATE":
            continue
        if reject:
            c["status"] = "RETIRED"
            c["updated_at"] = now
            lines.append(f"  [REJECTED] {c['id']} -> RETIRED")
            continue
        if int(c.get("attempts", 0)) >= MAX_PROMOTION_ATTEMPTS:
            c["status"] = "BLOCKED"
            c["updated_at"] = now
            lines.append(f"  [!] BLOCKED {c['id']}: exceeded {MAX_PROMOTION_ATTEMPTS} promotion attempts.")
            continue
        if _is_weakening_rule(str(c.get("title", "")), str(c.get("rule_text", ""))):
            c["status"] = "BLOCKED"
            c["updated_at"] = now
            lines.append(f"  [!] BLOCKED {c['id']}: forbidden weakening of tests/validators/security.")
            continue

        is_global = c.get("scope") == "global" or not c.get("reversible", True)
        auto_eligible = (not is_global) and (int(c.get("recurrence", 1)) >= 2)
        if not approve and not auto_eligible:
            reason = "global/non-reversible invariant requires --approve" if is_global else "single incident (recurrence < 2); pass --approve to promote"
            lines.append(f"  [NEEDS-APPROVAL] {c['id']} ({c.get('target_module')}): {reason}")
            continue

        if verify_gates and not gates_checked:
            gates_ok, gate_logs = _run_promotion_gates()
            gates_checked = True
            lines.extend(f"  {gl}" for gl in gate_logs)

        if verify_gates and not gates_ok:
            c["attempts"] = int(c.get("attempts", 0)) + 1
            if c["attempts"] >= MAX_PROMOTION_ATTEMPTS:
                c["status"] = "BLOCKED"
                lines.append(f"  [!] BLOCKED {c['id']}: gates failed {c['attempts']} time(s).")
            else:
                lines.append(f"  [DEFERRED] {c['id']}: gates failed (attempt {c['attempts']}/{MAX_PROMOTION_ATTEMPTS}).")
            c["updated_at"] = now
            continue

        c["status"] = "APPROVED"
        c["updated_at"] = now
        mode = "explicit --approve" if approve else "auto (local reversible, recurrence >= 2)"
        lines.append(f"  [APPROVED] {c['id']} -> [{c['rule_id']}] in {c['target_module']} ({mode})")

    if not dry_run:
        _save_candidates(candidates, candidates_file)
    else:
        lines.append("  [DRY-RUN] No promotion changes written.")
    return True, "\n".join(lines)


def apply_approved_candidates(
    *,
    cand_id: str | None = None,
    rollback_id: str | None = None,
    dry_run: bool = False,
    record_journal: bool = True,
    modules_dir: Path | None = None,
    candidates_file: Path | None = None,
) -> tuple[bool, str]:
    """Applies APPROVED candidates atomically to rule modules (with <80L check and rollback)."""
    target_dir = modules_dir or MODULES_DIR
    candidates = _load_candidates(candidates_file)
    if not candidates:
        return True, "[INFO] [RSI Apply] No learning candidates found."

    now = _utc_now_iso()
    lines = ["=== [RSI LEARNING APPLY] ==="]

    if rollback_id:
        match = next((c for c in candidates if c.get("id") == rollback_id), None)
        if not match:
            return False, f"[FAIL] Candidate '{rollback_id}' not found."
        backup = match.get("backup_text")
        mod_path = target_dir / str(match.get("target_module", ""))
        if backup is None or not mod_path.exists():
            return False, f"[FAIL] No rollback snapshot available for '{rollback_id}'."
        if not dry_run:
            mod_path.write_text(str(backup), encoding="utf-8")
            match["status"] = "RETIRED"
            match["updated_at"] = now
            _save_candidates(candidates, candidates_file)
        lines.append(f"  [ROLLBACK] Restored {mod_path.name} and marked {rollback_id} RETIRED.")
        return True, "\n".join(lines)

    approved = [c for c in candidates if c.get("status") == "APPROVED" and (cand_id is None or c.get("id") == cand_id)]
    if not approved:
        return True, "[INFO] [RSI Apply] No APPROVED candidates awaiting application."

    ok_all = True
    for c in approved:
        mod_name = str(c.get("target_module", "pattern_recognition.md"))
        mod_path = target_dir / mod_name
        if not mod_path.exists():
            lines.append(f"  [FAIL] Target module missing: {mod_name} ({c['id']})")
            ok_all = False
            continue
        original_text = mod_path.read_text(encoding="utf-8")
        rid = str(c.get("rule_id", "")).strip("[]")
        if f"[{rid}]" in original_text:
            lines.append(f"  [FAIL] Duplicate rule ID [{rid}] already present in {mod_name} ({c['id']})")
            ok_all = False
            continue

        new_line = f"- **[{rid}] {c['title']}:** {c['rule_text']}"
        non_empty_after = len([ln for ln in (original_text.splitlines() + [new_line]) if ln.strip()])
        if non_empty_after > MAX_LINES_PER_MODULE:
            lines.append(f"  [FAIL] {mod_name} would exceed {MAX_LINES_PER_MODULE}L ceiling ({non_empty_after}L) for {c['id']}")
            c["attempts"] = int(c.get("attempts", 0)) + 1
            if c["attempts"] >= MAX_PROMOTION_ATTEMPTS:
                c["status"] = "BLOCKED"
            ok_all = False
            continue

        if dry_run:
            lines.append(f"  [DRY-RUN] Would append [{rid}] to {mod_name} ({non_empty_after}/{MAX_LINES_PER_MODULE}L)")
            continue

        updated = original_text.rstrip() + "\n" + new_line + "\n"
        mod_path.write_text(updated, encoding="utf-8")
        c["backup_text"] = original_text
        c["status"] = "PROBATION"
        c["applied_at"] = now
        c["updated_at"] = now
        lines.append(f"  [APPLIED] {c['id']} -> [{rid}] in {mod_name} (status=PROBATION, {non_empty_after}/{MAX_LINES_PER_MODULE}L)")
        if record_journal and modules_dir is None:
            _append_journal_event(
                str(c.get("kind", "LESSON")),
                f"Applied [{rid}]: {c['title']}",
                str(c.get("rule_text", "")),
                str(c.get("rationale", "")),
                ["rsi", "autocap", mod_name.replace(".md", "")],
            )

    if not dry_run:
        _save_candidates(candidates, candidates_file)
    return ok_all, "\n".join(lines)


def build_candidate_status_report(candidates_file: Path | None = None) -> dict:
    """Builds a deterministic lifecycle report for all learning candidates."""
    candidates = _load_candidates(candidates_file)
    counts = {status: 0 for status in CANDIDATE_STATUSES}
    for candidate in candidates:
        status = str(candidate.get("status", "CANDIDATE"))
        counts[status] = counts.get(status, 0) + 1

    scopes = {"local": 0, "global": 0}
    risks = {"needs_approval": 0, "blocked": 0, "aging_probation": 0}
    items = []
    for candidate in candidates:
        status = str(candidate.get("status", "CANDIDATE"))
        scope = str(candidate.get("scope", "local"))
        if scope in scopes:
            scopes[scope] += 1
        recurrence = int(candidate.get("recurrence", 1))
        attempts = int(candidate.get("attempts", 0))
        hits = int(candidate.get("hits_since_apply", 0))
        recurred = int(candidate.get("recurred_since_apply", 0))
        age_days = 0
        applied_at = candidate.get("applied_at")
        if isinstance(applied_at, str) and applied_at:
            try:
                dt = datetime.fromisoformat(applied_at.replace("Z", "+00:00"))
                age_days = max(0, (datetime.now(timezone.utc) - dt).days)
            except Exception:
                age_days = 0

        risk_score = min(100, recurrence * 10 + attempts * 20 + recurred * 25 + (20 if status == "BLOCKED" else 0))
        if status == "CANDIDATE" and (scope == "global" or not candidate.get("reversible", True)):
            risks["needs_approval"] += 1
        if status == "BLOCKED":
            risks["blocked"] += 1
        if status == "PROBATION" and age_days >= 7:
            risks["aging_probation"] += 1

        items.append({
            "id": candidate.get("id"),
            "title": candidate.get("title", ""),
            "status": status,
            "scope": scope,
            "target_module": candidate.get("target_module", ""),
            "rule_id": candidate.get("rule_id", ""),
            "recurrence": recurrence,
            "attempts": attempts,
            "hits_since_apply": hits,
            "recurred_since_apply": recurred,
            "age_days_after_apply": age_days,
            "risk_score": risk_score,
        })

    return {
        "schema_version": "1.0",
        "generated_at": _utc_now_iso(),
        "total": len(candidates),
        "counts": counts,
        "scopes": scopes,
        "risks": risks,
        "candidates": items,
    }


def format_candidate_status_report(report: dict) -> str:
    lines = ["=== [RSI CANDIDATE STATUS] ==="]
    lines.append("Lifecycle: " + ", ".join(f"{status}={report['counts'].get(status, 0)}" for status in CANDIDATE_STATUSES))
    lines.append(f"Total: {report['total']} | local={report['scopes']['local']} | global={report['scopes']['global']}")
    for candidate in sorted(report["candidates"], key=lambda item: (-item["risk_score"], item["id"] or "")):
        lines.append(
            f"  - {candidate['id']} | {candidate['status']} | risk={candidate['risk_score']} "
            f"| rec={candidate['recurrence']} | attempts={candidate['attempts']} "
            f"| {candidate['target_module']} [{candidate['rule_id']}] : {candidate['title']}"
        )
    return "\n".join(lines)


def build_candidate_status_sarif(report: dict) -> dict:
    """Projects lifecycle status into a SARIF 2.1.0 compliant document for CI code scanning."""
    results = []
    for candidate in report.get("candidates", []):
        status = str(candidate.get("status", "CANDIDATE"))
        if status == "BLOCKED":
            level = "error"
        elif status in ("CANDIDATE", "PROBATION"):
            level = "warning"
        else:
            level = "note"
        module = str(candidate.get("target_module", "pattern_recognition.md"))
        message = (
            f"{candidate.get('id', 'unknown')} [{status}] risk={candidate.get('risk_score', 0)} "
            f"recurrence={candidate.get('recurrence', 1)} attempts={candidate.get('attempts', 0)} "
            f"module={module} rule={candidate.get('rule_id', '')}: {candidate.get('title', '')}"
        )
        results.append({
            "ruleId": f"RSI-CANDIDATE-{status}",
            "level": level,
            "message": {"text": message},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": f".agents/rules/modules/{module}"},
                    }
                }
            ],
            "properties": candidate,
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "rsi-memory-engine",
                        "version": str(report.get("schema_version", "1.0")),
                        "rules": [
                            {
                                "id": f"RSI-CANDIDATE-{status}",
                                "name": f"Candidate{status.title()}",
                                "shortDescription": {"text": f"Lifecycle candidate in state {status}."},
                            }
                            for status in CANDIDATE_STATUSES
                        ],
                    }
                },
                "properties": {
                    "total": report.get("total", 0),
                    "counts": report.get("counts", {}),
                    "scopes": report.get("scopes", {}),
                    "risks": report.get("risks", {}),
                },
                "results": results,
            }
        ],
    }


def render_candidate_status_report(report: dict, output_format: str = "text") -> str:
    if output_format == "json":
        return json.dumps(report, indent=2, ensure_ascii=True)
    if output_format == "sarif":
        return json.dumps(build_candidate_status_sarif(report), indent=2, ensure_ascii=True)
    return format_candidate_status_report(report)


def calculate_evidence_score(candidate: dict, min_age_days: int = 7) -> dict:
    """Calculates deterministic evidence quality for a probationary rule."""
    recurrence = int(candidate.get("recurrence", 1))
    hits = int(candidate.get("hits_since_apply", 0))
    recurred = int(candidate.get("recurred_since_apply", 0))
    attempts = int(candidate.get("attempts", 0))
    age_days = 0
    applied_at = candidate.get("applied_at")
    if isinstance(applied_at, str) and applied_at:
        try:
            dt = datetime.fromisoformat(applied_at.replace("Z", "+00:00"))
            age_days = max(0, (datetime.now(timezone.utc) - dt).days)
        except Exception:
            age_days = 0

    positive = min(40, hits * 20) + min(30, recurrence * 10) + min(20, age_days * 2)
    negative = recurred * 25 + attempts * 10
    score = max(0, min(100, positive - negative))
    decision = "RETIRED" if recurred >= 2 else ("PROVEN" if score >= 70 and age_days >= min_age_days else "PROBATION")
    return {
        "score": score,
        "positive": positive,
        "negative": negative,
        "age_days": age_days,
        "decision": decision,
    }


def consolidate_learning(
    *,
    min_age_days: int = 7,
    dry_run: bool = False,
    modules_dir: Path | None = None,
    candidates_file: Path | None = None,
) -> tuple[bool, str]:
    """Updates lifecycle states (PROBATION -> PROVEN / RETIRED) and reports module bloat risks."""
    target_dir = modules_dir or MODULES_DIR
    candidates = _load_candidates(candidates_file)
    now_dt = datetime.now(timezone.utc)
    now = _utc_now_iso()
    lines = ["=== [RSI LEARNING CONSOLIDATION] ==="]

    for c in candidates:
        if c.get("status") != "PROBATION":
            continue
        evidence = calculate_evidence_score(c, min_age_days=min_age_days)
        recurred = int(c.get("recurred_since_apply", 0))
        hits = int(c.get("hits_since_apply", 0))
        age_days = evidence["age_days"]
        if evidence["decision"] == "RETIRED":
            c["status"] = "RETIRED"
            c["updated_at"] = now
            lines.append(f"  [RETIRED] {c['id']} ([{c.get('rule_id')}]): recurred {recurred} time(s) after apply; evidence score={evidence['score']}.")
        elif evidence["decision"] == "PROVEN":
            c["status"] = "PROVEN"
            c["updated_at"] = now
            lines.append(f"  [PROVEN] {c['id']} ([{c.get('rule_id')}]): evidence score={evidence['score']} (age={age_days}d, hits={hits}).")

    counts = {st: 0 for st in CANDIDATE_STATUSES}
    for c in candidates:
        st = str(c.get("status", "CANDIDATE"))
        counts[st] = counts.get(st, 0) + 1
    lines.append("Lifecycle: " + ", ".join(f"{k}={counts[k]}" for k in CANDIDATE_STATUSES))

    if target_dir.exists():
        for mod in sorted(target_dir.glob("*.md")):
            try:
                cnt = len([ln for ln in mod.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()])
                if cnt >= int(MAX_LINES_PER_MODULE * 0.8):
                    lines.append(f"  [BLOAT-WARN] {mod.name}: {cnt}/{MAX_LINES_PER_MODULE} lines")
            except Exception:
                continue

    if not dry_run and candidates:
        _save_candidates(candidates, candidates_file)
    elif dry_run:
        lines.append("  [DRY-RUN] No consolidation changes written.")
    return True, "\n".join(lines)

def main():
    parser = argparse.ArgumentParser(description="RSI Modular Memory Engine")
    parser.add_argument("--audit", action="store_true", help="Verify module (<80L) and specialist persona (<40L) ceilings")
    parser.add_argument("--inject", nargs="*", help="Dynamically inject relevant rule modules for specified files")
    parser.add_argument("--diagnose", action="store_true", help="Instant pattern diagnosis on latest failed trajectory")
    parser.add_argument("--persona", type=str, metavar="NAME", help="Extract CORE + targeted specialist persona from rsi_specialist.md")
    parser.add_argument("--list-personas", action="store_true", help="List available specialist personas and line counts")
    parser.add_argument("--propose", action="store_true", help="Show resolved failures awaiting Phase 3 review and next available rule IDs")
    parser.add_argument("--capture", action="store_true", help="Capture explicit or session FAIL->PASS learning candidates")
    parser.add_argument("--promote", action="store_true", help="Evaluate and promote eligible learning candidates")
    parser.add_argument("--apply", action="store_true", help="Apply APPROVED candidates atomically to rule modules")
    parser.add_argument("--consolidate", action="store_true", help="Consolidate PROBATION rules into PROVEN or RETIRED")
    parser.add_argument("--status", action="store_true", help="Report candidate lifecycle counts, scopes, risks, and evidence")
    parser.add_argument("--format", choices=("text", "json", "sarif"), default="text", help="Output format for --status (default: text)")
    parser.add_argument("--json", action="store_true", help="Emit --status report as JSON (alias for --format json)")
    parser.add_argument("--ingest-gates", nargs="+", metavar="JSON_FILE", help="Ingest reviewed gate sidecar/report JSON files as learning candidates")
    parser.add_argument("--review", action="store_true", help="List candidates during --promote")
    parser.add_argument("--approve", action="store_true", help="Explicitly approve candidate(s) during --promote")
    parser.add_argument("--reject", action="store_true", help="Reject candidate(s) during --promote")
    parser.add_argument("--verify-gates", action="store_true", help="Run security_audit, fullstack_eval, and sprint-gate before promoting")
    parser.add_argument("--id", type=str, metavar="CAND_ID", help="Target a specific candidate ID")
    parser.add_argument("--rollback", type=str, metavar="CAND_ID", help="Rollback an applied candidate snapshot")
    parser.add_argument("--title", type=str, help="Candidate title for --capture")
    parser.add_argument("--rule-text", type=str, help="Candidate rule body for --capture")
    parser.add_argument("--module", type=str, help="Target rule module filename for --capture")
    parser.add_argument("--kind", choices=VALID_CANDIDATE_KINDS, default="LESSON", help="Candidate kind for --capture")
    parser.add_argument("--scope", choices=("local", "global"), help="Candidate scope override for --capture")
    parser.add_argument("--evidence", action="append", default=[], help="Evidence reference (repeatable) for --capture")
    parser.add_argument("--rationale", type=str, default="", help="Rationale for --capture")
    parser.add_argument("--rejected", action="append", default=[], help="Rejected alternative (repeatable) for --capture")
    parser.add_argument("--automatable", action="store_true", help="Mark candidate as automatable via deterministic check")
    parser.add_argument("--min-age-days", type=int, default=7, help="Minimum days in PROBATION before PROVEN in --consolidate")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
    args = parser.parse_args()

    if args.audit:
        success = audit_memory_modules()
        sys.exit(0 if success else 1)

    if args.capture:
        ok, output = capture_candidates(
            title=args.title,
            rule_text=args.rule_text,
            module=args.module,
            kind=args.kind,
            scope=args.scope,
            evidence=args.evidence,
            rationale=args.rationale,
            rejected=args.rejected,
            automatable=args.automatable,
            dry_run=args.dry_run,
        )
        print(output)
        sys.exit(0 if ok else 1)

    if args.promote:
        ok, output = promote_candidates(
            review=args.review,
            cand_id=args.id,
            approve=args.approve,
            reject=args.reject,
            verify_gates=args.verify_gates,
            dry_run=args.dry_run,
        )
        print(output)
        sys.exit(0 if ok else 1)

    if args.apply or args.rollback:
        ok, output = apply_approved_candidates(
            cand_id=args.id,
            rollback_id=args.rollback,
            dry_run=args.dry_run,
        )
        print(output)
        sys.exit(0 if ok else 1)

    if args.consolidate:
        ok, output = consolidate_learning(
            min_age_days=args.min_age_days,
            dry_run=args.dry_run,
        )
        print(output)
        sys.exit(0 if ok else 1)

    if args.ingest_gates:
        ok, output = ingest_gate_findings(args.ingest_gates, dry_run=args.dry_run)
        print(output)
        sys.exit(0 if ok else 1)

    if args.status:
        report = build_candidate_status_report()
        status_format = "json" if args.json else args.format
        print(render_candidate_status_report(report, status_format))
        sys.exit(0)

    if args.propose:
        print(propose_learning_candidates())
        sys.exit(0)

    if args.list_personas:
        list_personas()
        sys.exit(0)

    if args.persona:
        ok, output = resolve_persona(args.persona)
        print(output)
        sys.exit(0 if ok else 1)

    if args.diagnose:
        diagnose_trajectory()
        sys.exit(0)

    if args.inject is not None:
        if len(args.inject) == 0:
            print("Usage: --inject [file1] [file2] ...")
        else:
            print(resolve_context(args.inject))
        sys.exit(0)

    parser.print_help()

if __name__ == "__main__":
    main()

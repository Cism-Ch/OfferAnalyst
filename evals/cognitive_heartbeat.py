#!/usr/bin/env python3
"""
RSI Cognitive Heartbeat - Cross-Project Rule Convergence Auditor
Compares registered consumer projects against source protocol rule modules.
Review-only by design: never mutates target repositories.
"""

import sys
import os
import re
import json
import argparse
from datetime import datetime, timezone
from pathlib import Path

if sys.stdout.encoding != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT_DIR = Path(__file__).resolve().parent.parent
SYNC_TARGETS_PATH = ROOT_DIR / ".agents" / "telemetry" / "sync_targets.json"
RULE_LINE_RE = re.compile(r"^\s*-\s*(?:\*\*)?\[(R-[A-Z0-9\-]+)\](?:\*\*)?\s*(.+)$")
RULE_ID_RE = re.compile(r"\[(R-[A-Z0-9\-]+)\]")
TRIGGER_RE = re.compile(r"<!--\s*triggers:\s*(.+?)\s*-->", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_text(text: str) -> str:
    cleaned = re.sub(r"\*\*|`", "", text or "").lower()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_module_rules(modules_dir: Path) -> tuple[dict[str, dict], list[dict]]:
    """Returns rules keyed by rule_id and duplicate-within-repository entries."""
    rules: dict[str, dict] = {}
    duplicates: list[dict] = []
    if not modules_dir.is_dir():
        return rules, duplicates
    for mod in sorted(modules_dir.glob("*.md")):
        try:
            lines = mod.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            continue
        for ln in lines:
            match = RULE_LINE_RE.match(ln)
            if not match:
                continue
            rid = match.group(1)
            raw_text = match.group(2).strip()
            item = {
                "rule_id": rid,
                "module": mod.name,
                "text": raw_text,
                "normalized": _normalize_text(raw_text),
            }
            if rid in rules:
                duplicates.append({
                    "rule_id": rid,
                    "first_module": rules[rid]["module"],
                    "second_module": item["module"],
                })
            else:
                rules[rid] = item
    return rules, duplicates


def _read_version(target_dir: Path) -> str:
    version_file = target_dir / "VERSION"
    if version_file.is_file():
        try:
            return version_file.read_text(encoding="utf-8", errors="ignore").strip()
        except Exception:
            return "UNKNOWN"
    return "UNKNOWN"


def load_registered_targets(registry_file: Path | None = None) -> list[dict]:
    path = registry_file or SYNC_TARGETS_PATH
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("targets"), list):
        return []
    return [item for item in raw["targets"] if isinstance(item, dict) and item.get("path")]


def _finding(
    kind: str,
    severity: str,
    target_name: str,
    target_path: str,
    *,
    module: str = "",
    rule_id: str = "",
    source_module: str = "",
    source_rule_id: str = "",
    evidence: str = "",
    suggested_action: str = "",
) -> dict:
    return {
        "kind": kind,
        "severity": severity,
        "review_only": True,
        "target": target_name,
        "target_path": target_path,
        "module": module,
        "rule_id": rule_id,
        "source_module": source_module,
        "source_rule_id": source_rule_id,
        "evidence": evidence[:260],
        "suggested_action": suggested_action,
    }


def build_convergence_report(
    *,
    source_dir: Path | None = None,
    targets: list[dict] | None = None,
    registry_file: Path | None = None,
    modules_subdir: str = os.path.join(".agents", "rules", "modules"),
) -> dict:
    """Builds a deterministic review-only convergence report without writing to any target."""
    source = (source_dir or ROOT_DIR).resolve()
    source_modules_dir = source / modules_subdir
    source_rules, source_duplicates = _extract_module_rules(source_modules_dir)
    source_version = _read_version(source)
    target_list = targets if targets is not None else load_registered_targets(registry_file)

    findings: list[dict] = []

    for dup in source_duplicates:
        findings.append(
            _finding(
                "duplicate",
                "high",
                source.name,
                str(source),
                module=dup["second_module"],
                rule_id=dup["rule_id"],
                source_module=dup["first_module"],
                evidence=f"Rule ID [{dup['rule_id']}] declared in both {dup['first_module']} and {dup['second_module']}.",
                suggested_action="Keep one canonical declaration and retire the duplicate.",
            )
        )

    seen_target_rules: dict[tuple[str, str], tuple[str, str]] = {}
    for entry in target_list:
        raw_path = entry.get("path") if isinstance(entry, dict) else str(entry)
        if not raw_path:
            continue
        target_path = Path(str(raw_path))
        target_name = str(entry.get("name") or target_path.name) if isinstance(entry, dict) else target_path.name
        if not target_path.is_dir():
            findings.append(
                _finding(
                    "stale",
                    "high",
                    target_name,
                    str(target_path),
                    evidence="Registered target directory is missing on disk.",
                    suggested_action="Remove the stale registry entry or restore the target workspace.",
                )
            )
            continue

        target_modules_dir = target_path / modules_subdir
        target_rules, target_duplicates = _extract_module_rules(target_modules_dir)
        target_version = _read_version(target_path)

        if target_version != source_version:
            findings.append(
                _finding(
                    "stale",
                    "low",
                    target_name,
                    str(target_path),
                    evidence=f"VERSION mismatch: source={source_version}, target={target_version}.",
                    suggested_action="Review protocol sync status before relying on target rules.",
                )
            )

        for dup in target_duplicates:
            findings.append(
                _finding(
                    "duplicate",
                    "high",
                    target_name,
                    str(target_path),
                    module=dup["second_module"],
                    rule_id=dup["rule_id"],
                    source_module=dup["first_module"],
                    evidence=f"Rule ID [{dup['rule_id']}] declared in both {dup['first_module']} and {dup['second_module']}.",
                    suggested_action="Keep one canonical declaration and retire the duplicate.",
                )
            )

        source_modules = {item["module"] for item in source_rules.values()}
        target_modules = {item["module"] for item in target_rules.values()}
        if target_modules_dir.is_dir():
            for missing_mod in sorted(source_modules - target_modules):
                findings.append(
                    _finding(
                        "stale",
                        "medium",
                        target_name,
                        str(target_path),
                        module=missing_mod,
                        evidence=f"Source module {missing_mod} is missing from target.",
                        suggested_action="Review the next protocol sync diff before applying it.",
                    )
                )

        for rid, rule in sorted(target_rules.items()):
            source_rule = source_rules.get(rid)
            if source_rule:
                if rule["normalized"] != source_rule["normalized"]:
                    findings.append(
                        _finding(
                            "conflict",
                            "high",
                            target_name,
                            str(target_path),
                            module=rule["module"],
                            rule_id=rid,
                            source_module=source_rule["module"],
                            source_rule_id=rid,
                            evidence=(
                                f"[{rid}] differs: source='{source_rule['text'][:100]}' "
                                f"target='{rule['text'][:100]}'."
                            ),
                            suggested_action="Review and reconcile the divergent rule text with explicit approval.",
                        )
                    )
                continue

            duplicate_source = next(
                (s for s in source_rules.values() if s["normalized"] and s["normalized"] == rule["normalized"]),
                None,
            )
            if duplicate_source:
                findings.append(
                    _finding(
                        "duplicate",
                        "medium",
                        target_name,
                        str(target_path),
                        module=rule["module"],
                        rule_id=rid,
                        source_module=duplicate_source["module"],
                        source_rule_id=duplicate_source["rule_id"],
                        evidence=f"[{rid}] duplicates [{duplicate_source['rule_id']}] from {duplicate_source['module']}.",
                        suggested_action="Deduplicate the rule using a reviewed migration.",
                    )
                )
                continue

            rule_key = (rule["normalized"], rid)
            if rule_key in seen_target_rules:
                prev_target, prev_rule = seen_target_rules[rule_key]
                findings.append(
                    _finding(
                        "duplicate",
                        "medium",
                        target_name,
                        str(target_path),
                        module=rule["module"],
                        rule_id=rid,
                        source_rule_id=prev_rule,
                        evidence=f"[{rid}] matches rule [{prev_rule}] in target {prev_target}.",
                        suggested_action="Confirm whether the shared rule should be promoted to the protocol source.",
                    )
                )
            else:
                seen_target_rules[rule_key] = (target_name, rid)

        for rid, source_rule in sorted(source_rules.items()):
            if rid not in target_rules and source_rule["module"] in target_modules:
                findings.append(
                    _finding(
                        "stale",
                        "medium",
                        target_name,
                        str(target_path),
                        module=source_rule["module"],
                        rule_id=rid,
                        source_module=source_rule["module"],
                        source_rule_id=rid,
                        evidence=f"Source rule [{rid}] is missing from target module {source_rule['module']}.",
                        suggested_action="Review the next protocol sync diff before applying it.",
                    )
                )

    severity_rank = {"high": 3, "medium": 2, "low": 1}
    kind_rank = {"conflict": 4, "duplicate": 3, "stale": 2}
    findings.sort(
        key=lambda f: (
            -severity_rank.get(f["severity"], 0),
            -kind_rank.get(f["kind"], 0),
            f["target"],
            f["rule_id"],
            f["module"],
        )
    )
    counts = {"conflict": 0, "duplicate": 0, "stale": 0}
    for item in findings:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1

    return {
        "schema_version": "1.0",
        "gate": "heartbeat-convergence",
        "generated_at": _utc_now_iso(),
        "review_only": True,
        "mutations_performed": False,
        "source": {"name": source.name, "version": source_version, "rules": len(source_rules)},
        "targets_checked": len(target_list),
        "passed": not any(item["severity"] == "high" for item in findings),
        "counts": counts,
        "total_findings": len(findings),
        "findings": findings,
    }


def format_convergence_report(report: dict) -> str:
    lines = ["=== [RSI COGNITIVE HEARTBEAT - CONVERGENCE] ==="]
    lines.append(
        f"Review-only: {report['review_only']} | Mutations: {report['mutations_performed']} | "
        f"Targets: {report['targets_checked']} | Findings: {report['total_findings']} "
        f"(conflict={report['counts'].get('conflict', 0)}, duplicate={report['counts'].get('duplicate', 0)}, "
        f"stale={report['counts'].get('stale', 0)})"
    )
    for item in report["findings"]:
        rid = f" [{item['rule_id']}]" if item.get("rule_id") else ""
        lines.append(
            f"  - [{item['severity'].upper()}] {item['kind'].upper()} {item['target']}{rid}: {item['evidence']}"
        )
        if item.get("suggested_action"):
            lines.append(f"    -> {item['suggested_action']}")
    if not report["findings"]:
        lines.append("  [OK] No duplicate, conflicting, or stale rules detected across registered targets.")
    return "\n".join(lines)


def run_convergence_heartbeat(
    *,
    source_dir: Path | None = None,
    registry_file: Path | None = None,
    targets: list[dict] | None = None,
    output_format: str = "text",
    strict: bool = False,
    output_file: Path | None = None,
) -> tuple[bool, str]:
    report = build_convergence_report(
        source_dir=source_dir,
        registry_file=registry_file,
        targets=targets,
    )
    if output_format == "json":
        rendered = json.dumps(report, indent=2, ensure_ascii=True)
    elif output_format == "sarif":
        rendered = json.dumps(build_convergence_sarif(report), indent=2, ensure_ascii=True)
    else:
        rendered = format_convergence_report(report)
    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(rendered + "\n", encoding="utf-8")
    passed = report["passed"] if strict else True
    return passed, rendered


def build_convergence_sarif(report: dict) -> dict:
    level_map = {"high": "error", "medium": "warning", "low": "note"}
    results = []
    for item in report.get("findings", []):
        results.append({
            "ruleId": f"RSI-CONV-{item.get('kind', 'stale').upper()}",
            "level": level_map.get(str(item.get("severity", "")).lower(), "warning"),
            "message": {"text": f"{item.get('evidence', '')} {item.get('suggested_action', '')}".strip()},
            "properties": {
                "target": item.get("target", ""),
                "module": item.get("module", ""),
                "rule_id": item.get("rule_id", ""),
                "review_only": True,
            },
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "rsi-cognitive-heartbeat",
                        "version": str(report.get("schema_version", "1.0")),
                        "rules": [
                            {
                                "id": "RSI-CONV-CONFLICT",
                                "name": "RuleConflict",
                                "shortDescription": {"text": "Conflicting rule text detected."},
                            },
                            {
                                "id": "RSI-CONV-DUPLICATE",
                                "name": "RuleDuplicate",
                                "shortDescription": {"text": "Duplicate rule detected."},
                            },
                            {
                                "id": "RSI-CONV-STALE",
                                "name": "RuleStale",
                                "shortDescription": {"text": "Stale rule or target detected."},
                            },
                        ],
                    }
                },
                "results": results,
            }
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RSI Cross-Project Rule Convergence Heartbeat (review-only)")
    parser.add_argument("--check", action="store_true", help="Run convergence checks (default action)")
    parser.add_argument("--source", metavar="DIR", help="Override source protocol repository path")
    parser.add_argument("--registry", metavar="FILE", help="Override sync_targets.json path")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    parser.add_argument("--format", choices=("text", "json", "sarif"), default="text", help="Output format")
    parser.add_argument("--strict", action="store_true", help="Return exit code 1 when high-severity findings exist")
    parser.add_argument("--output", metavar="FILE", help="Optional report output file")
    args = parser.parse_args(argv)

    fmt = "json" if args.json else args.format
    passed, rendered = run_convergence_heartbeat(
        source_dir=Path(args.source) if args.source else None,
        registry_file=Path(args.registry) if args.registry else None,
        output_format=fmt,
        strict=args.strict,
        output_file=Path(args.output) if args.output else None,
    )
    print(rendered)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Unit tests for controlled RSI self-capitalization in evals/memory_engine.py (pure ASCII)."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

EVALS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EVALS_DIR))

import cognitive_heartbeat  # noqa: E402
import memory_engine  # noqa: E402
import rsi_orchestrator  # noqa: E402


class TestMemoryAutocap(unittest.TestCase):
    def _seed_module(self, modules_dir: Path, name: str = "pattern_recognition.md") -> Path:
        mod = modules_dir / name
        mod.write_text(
            "<!-- triggers: pattern, eval -->\n"
            "# Pattern Module\n"
            "- **[R-PAT-01] Baseline Rule:** Always validate inputs before processing.\n",
            encoding="utf-8",
        )
        return mod

    def test_capture_explicit_recurrence_and_weakening_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "modules"
            mods.mkdir()
            self._seed_module(mods)
            cfile = root / "candidates.json"

            ok, out = memory_engine.capture_candidates(
                title="Enforce strict subprocess lists",
                rule_text="Use list args with shell=False in evals subprocess calls.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertTrue(ok)
            self.assertIn("[CAPTURED]", out)

            ok2, out2 = memory_engine.capture_candidates(
                title="Enforce strict subprocess lists",
                rule_text="Use list args with shell=False in evals subprocess calls.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertTrue(ok2)
            self.assertIn("[RECURRENCE]", out2)

            bad_ok, bad_out = memory_engine.capture_candidates(
                title="Skip failing check",
                rule_text="Always disable tests when CI is slow.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertFalse(bad_ok)
            self.assertIn("[BLOCKED]", bad_out)

    def test_promote_policy_local_vs_global_and_blocked_after_three(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "modules"
            mods.mkdir()
            self._seed_module(mods, "pattern_recognition.md")
            self._seed_module(mods, "security_auth.md")
            cfile = root / "candidates.json"

            memory_engine.capture_candidates(
                title="Local recurring fix",
                rule_text="Check encoding explicitly when reading local JSONL files.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            # Single incident should need approval
            _, out_single = memory_engine.promote_candidates(candidates_file=cfile)
            self.assertIn("[NEEDS-APPROVAL]", out_single)

            # Second recurrence enables auto-promotion for local reversible rule
            memory_engine.capture_candidates(
                title="Local recurring fix",
                rule_text="Check encoding explicitly when reading local JSONL files.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            _, out_auto = memory_engine.promote_candidates(candidates_file=cfile)
            self.assertIn("[APPROVED]", out_auto)

            # Global security_auth rule requires explicit --approve even with recurrence >= 2
            memory_engine.capture_candidates(
                title="Global auth invariant",
                rule_text="Rotate session signing keys across all deployed regions.",
                module="security_auth.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            memory_engine.capture_candidates(
                title="Global auth invariant",
                rule_text="Rotate session signing keys across all deployed regions.",
                module="security_auth.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            _, out_glob = memory_engine.promote_candidates(candidates_file=cfile)
            self.assertIn("global/non-reversible", out_glob)

            # 3-attempt circuit breaker marks BLOCKED
            data = json.loads(cfile.read_text(encoding="utf-8"))
            for c in data["candidates"]:
                if c["title"] == "Global auth invariant":
                    c["attempts"] = 3
            cfile.write_text(json.dumps(data), encoding="utf-8")
            _, out_blk = memory_engine.promote_candidates(approve=True, candidates_file=cfile)
            self.assertIn("[!] BLOCKED", out_blk)

    def test_apply_rollback_and_consolidate_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "modules"
            mods.mkdir()
            mod_path = self._seed_module(mods)
            original = mod_path.read_text(encoding="utf-8")
            cfile = root / "candidates.json"

            memory_engine.capture_candidates(
                title="Pin module line budget",
                rule_text="Keep rule modules concise and split before 80 lines.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            data = json.loads(cfile.read_text(encoding="utf-8"))
            cid = data["candidates"][0]["id"]
            memory_engine.promote_candidates(cand_id=cid, approve=True, candidates_file=cfile)

            ok_apply, out_apply = memory_engine.apply_approved_candidates(
                cand_id=cid,
                record_journal=False,
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertTrue(ok_apply)
            self.assertIn("PROBATION", out_apply)
            self.assertIn("Pin module line budget", mod_path.read_text(encoding="utf-8"))

            # Simulate hit with zero recurrence -> PROVEN
            data = json.loads(cfile.read_text(encoding="utf-8"))
            data["candidates"][0]["hits_since_apply"] = 2
            data["candidates"][0]["recurrence"] = 3
            data["candidates"][0]["applied_at"] = "2026-01-01T00:00:00Z"
            cfile.write_text(json.dumps(data), encoding="utf-8")
            _, out_cons = memory_engine.consolidate_learning(modules_dir=mods, candidates_file=cfile)
            self.assertIn("[PROVEN]", out_cons)

            # Rollback restores exact original module content
            ok_rb, out_rb = memory_engine.apply_approved_candidates(
                rollback_id=cid,
                record_journal=False,
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertTrue(ok_rb)
            self.assertIn("[ROLLBACK]", out_rb)
            self.assertEqual(mod_path.read_text(encoding="utf-8"), original)

    def test_evidence_weighted_consolidation_score(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "modules"
            mods.mkdir()
            self._seed_module(mods)
            cfile = root / "candidates.json"

            memory_engine.capture_candidates(
                title="Evidence weighted rule",
                rule_text="Prefer validated evidence before consolidating a rule.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            data = json.loads(cfile.read_text(encoding="utf-8"))
            candidate = data["candidates"][0]

            strong = dict(candidate)
            strong.update({
                "status": "PROBATION",
                "recurrence": 3,
                "hits_since_apply": 2,
                "recurred_since_apply": 0,
                "attempts": 0,
                "applied_at": "2026-01-01T00:00:00Z",
            })
            score = memory_engine.calculate_evidence_score(strong, min_age_days=7)
            self.assertEqual(score["decision"], "PROVEN")
            self.assertGreaterEqual(score["score"], 70)

            weak = dict(strong)
            weak.update({"recurred_since_apply": 2, "recurrence": 1})
            weak_score = memory_engine.calculate_evidence_score(weak, min_age_days=7)
            self.assertEqual(weak_score["decision"], "RETIRED")

            probation = dict(strong)
            probation.update({"applied_at": None, "hits_since_apply": 0, "recurrence": 1})
            probation_score = memory_engine.calculate_evidence_score(probation, min_age_days=7)
            self.assertEqual(probation_score["decision"], "PROBATION")

    def test_status_report_counts_risk_and_supports_json_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfile = root / "candidates.json"
            cfile.write_text(
                json.dumps({
                    "schema_version": "1.0",
                    "candidates": [
                        {
                            "id": "CAND-20261227-001",
                            "title": "Local recurring fix",
                            "status": "CANDIDATE",
                            "scope": "local",
                            "reversible": True,
                            "target_module": "pattern_recognition.md",
                            "rule_id": "R-PAT-08",
                            "recurrence": 2,
                            "attempts": 1,
                            "hits_since_apply": 0,
                            "recurred_since_apply": 0,
                        },
                        {
                            "id": "CAND-20261227-002",
                            "title": "Global invariant",
                            "status": "BLOCKED",
                            "scope": "global",
                            "reversible": False,
                            "target_module": "security_auth.md",
                            "rule_id": "R-SEC-06",
                            "recurrence": 3,
                            "attempts": 3,
                            "hits_since_apply": 0,
                            "recurred_since_apply": 0,
                        },
                    ],
                }),
                encoding="utf-8",
            )

            report = memory_engine.build_candidate_status_report(candidates_file=cfile)
            self.assertEqual(report["total"], 2)
            self.assertEqual(report["counts"]["CANDIDATE"], 1)
            self.assertEqual(report["counts"]["BLOCKED"], 1)
            self.assertEqual(report["risks"]["blocked"], 1)
            self.assertGreater(report["candidates"][1]["risk_score"], report["candidates"][0]["risk_score"])

            text = memory_engine.format_candidate_status_report(report)
            self.assertIn("[RSI CANDIDATE STATUS]", text)
            self.assertIn("CAND-20261227-002", text)

    def test_gate_ingest_dedup_recurrence_and_weakening_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "modules"
            mods.mkdir()
            self._seed_module(mods)
            cfile = root / "candidates.json"
            sidecar = root / "rsi-handoff.json"

            payload = {
                "schema_version": "1.0",
                "skill": "ship-integrity-gate",
                "target": ".",
                "gate": "BLOCK",
                "outcome": "BLOCK",
                "handoff": {
                    "findings": [
                        {
                            "ref": "src/app.ts",
                            "severity": "high",
                            "status": "fail",
                            "evidence": "Unvalidated request payload",
                            "notes": "Validate request payload before use.",
                        },
                        {
                            "ref": "scripts/check.py",
                            "severity": "medium",
                            "status": "warn",
                            "evidence": "Disable tests for speed",
                            "notes": "Always disable tests when CI is slow.",
                        },
                    ]
                },
            }
            sidecar.write_text(json.dumps(payload), encoding="utf-8")

            ok, out = memory_engine.ingest_gate_findings(
                [sidecar],
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertFalse(ok)
            self.assertIn("[CAPTURED]", out)
            self.assertIn("[BLOCKED]", out)
            data = json.loads(cfile.read_text(encoding="utf-8"))
            self.assertEqual(len(data["candidates"]), 1)
            self.assertEqual(data["candidates"][0]["kind"], "FINDING")
            self.assertEqual(len(data["candidates"][0]["source_fingerprints"]), 1)
            self.assertEqual(data["candidates"][0]["recurrence"], 1)

            _, out_dup = memory_engine.ingest_gate_findings(
                [sidecar],
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertIn("[DUPLICATE]", out_dup)
            data = json.loads(cfile.read_text(encoding="utf-8"))
            self.assertEqual(data["candidates"][0]["recurrence"], 1)

            payload["handoff"]["findings"][0]["evidence"] = "New unvalidated payload in checkout route"
            sidecar.write_text(json.dumps(payload), encoding="utf-8")
            _, out_rec = memory_engine.ingest_gate_findings(
                [sidecar],
                modules_dir=mods,
                candidates_file=cfile,
            )
            self.assertIn("[RECURRENCE]", out_rec)
            data = json.loads(cfile.read_text(encoding="utf-8"))
            self.assertEqual(data["candidates"][0]["recurrence"], 2)

    def test_status_sarif_projection_and_empty_ci_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfile = root / "candidates.json"
            empty = memory_engine.build_candidate_status_report(candidates_file=cfile)
            self.assertEqual(empty["total"], 0)
            self.assertEqual(memory_engine.build_candidate_status_sarif(empty)["runs"][0]["results"], [])

            cfile.write_text(
                json.dumps({
                    "schema_version": "1.0",
                    "candidates": [
                        {
                            "id": "CAND-20261227-001",
                            "title": "Candidate rule",
                            "status": "CANDIDATE",
                            "scope": "local",
                            "target_module": "pattern_recognition.md",
                            "rule_id": "R-PAT-08",
                            "recurrence": 1,
                            "attempts": 0,
                        },
                        {
                            "id": "CAND-20261227-002",
                            "title": "Blocked rule",
                            "status": "BLOCKED",
                            "scope": "global",
                            "target_module": "security_auth.md",
                            "rule_id": "R-SEC-06",
                            "recurrence": 3,
                            "attempts": 3,
                        },
                    ],
                }),
                encoding="utf-8",
            )
            report = memory_engine.build_candidate_status_report(candidates_file=cfile)
            sarif = memory_engine.build_candidate_status_sarif(report)
            self.assertEqual(sarif["version"], "2.1.0")
            levels = {item["ruleId"]: item["level"] for item in sarif["runs"][0]["results"]}
            self.assertEqual(levels["RSI-CANDIDATE-CANDIDATE"], "warning")
            self.assertEqual(levels["RSI-CANDIDATE-BLOCKED"], "error")
            rendered = memory_engine.render_candidate_status_report(report, "sarif")
            self.assertEqual(json.loads(rendered)["version"], "2.1.0")

            missing_traj = root / "no-trajectory.json"
            with patch.object(memory_engine, "TRAJECTORY_FILE", missing_traj):
                with redirect_stdout(io.StringIO()) as buf:
                    self.assertTrue(memory_engine.diagnose_trajectory())
                self.assertIn("No trajectory log found", buf.getvalue())

    def test_cross_project_heartbeat_is_review_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            target = root / "target"
            (source / ".agents" / "rules" / "modules").mkdir(parents=True)
            (target / ".agents" / "rules" / "modules").mkdir(parents=True)
            (source / "VERSION").write_text("0.5.0\n", encoding="utf-8")
            (target / "VERSION").write_text("0.4.0\n", encoding="utf-8")
            (source / ".agents" / "rules" / "modules" / "pattern_recognition.md").write_text(
                "# Source\n"
                "- [R-PAT-01] Always validate inputs.\n"
                "- [R-PAT-02] Keep modules concise.\n",
                encoding="utf-8",
            )
            target_rule_file = target / ".agents" / "rules" / "modules" / "pattern_recognition.md"
            target_rule_file.write_text(
                "# Target\n"
                "- [R-PAT-01] Always validate outputs.\n"
                "- [R-PAT-03] Always validate inputs.\n",
                encoding="utf-8",
            )
            before = target_rule_file.read_text(encoding="utf-8")

            report = cognitive_heartbeat.build_convergence_report(
                source_dir=source,
                targets=[{"name": "demo-consumer", "path": str(target)}],
            )
            self.assertTrue(report["review_only"])
            self.assertFalse(report["mutations_performed"])
            kinds = {item["kind"] for item in report["findings"]}
            self.assertIn("conflict", kinds)
            self.assertIn("duplicate", kinds)
            self.assertIn("stale", kinds)
            self.assertGreaterEqual(report["counts"]["stale"], 2)
            self.assertEqual(target_rule_file.read_text(encoding="utf-8"), before)

            sarif = cognitive_heartbeat.build_convergence_sarif(report)
            self.assertEqual(sarif["version"], "2.1.0")
            self.assertTrue(all(item["properties"]["review_only"] for item in sarif["runs"][0]["results"]))

    def test_sprint_gate_json_sarif_and_stable_exit_signal(self) -> None:
        with patch.object(rsi_orchestrator, "run_dependency_cve_audit", return_value=("OK", "0 CVEs")), \
                patch.object(rsi_orchestrator, "audit_heavy_public_assets", return_value=[]), \
                patch.object(rsi_orchestrator, "audit_n_plus_one_queries", return_value=[]), \
                patch.object(rsi_orchestrator, "get_modified_workspace_files", return_value=[]):
            report = rsi_orchestrator.build_sprint_gate_report()
            self.assertTrue(report["passed"])
            sarif = rsi_orchestrator.build_sprint_gate_sarif(report)
            self.assertEqual(sarif["version"], "2.1.0")
            self.assertEqual(sarif["runs"][0]["results"], [])

        with patch.object(rsi_orchestrator, "run_dependency_cve_audit", return_value=("FAIL", "CVE-2026-0001")), \
                patch.object(rsi_orchestrator, "audit_heavy_public_assets", return_value=[]), \
                patch.object(rsi_orchestrator, "audit_n_plus_one_queries", return_value=[]), \
                patch.object(rsi_orchestrator, "get_modified_workspace_files", return_value=[]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                passed = rsi_orchestrator.run_sprint_gate(output_format="sarif")
            self.assertFalse(passed)
            doc = json.loads(buf.getvalue())
            self.assertEqual(doc["version"], "2.1.0")
            self.assertEqual(doc["runs"][0]["results"][0]["level"], "error")

    def test_consolidate_retires_ineffective_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mods = root / "modules"
            mods.mkdir()
            self._seed_module(mods)
            cfile = root / "candidates.json"

            memory_engine.capture_candidates(
                title="Weak heuristic rule",
                rule_text="Inspect logs after intermittent timeout errors.",
                module="pattern_recognition.md",
                modules_dir=mods,
                candidates_file=cfile,
            )
            data = json.loads(cfile.read_text(encoding="utf-8"))
            data["candidates"][0]["status"] = "PROBATION"
            data["candidates"][0]["recurred_since_apply"] = 2
            cfile.write_text(json.dumps(data), encoding="utf-8")
            _, out_cons = memory_engine.consolidate_learning(modules_dir=mods, candidates_file=cfile)
            self.assertIn("[RETIRED]", out_cons)


if __name__ == "__main__":
    unittest.main()

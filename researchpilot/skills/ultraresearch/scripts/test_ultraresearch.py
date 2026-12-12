#!/usr/bin/env python3
"""Offline unit tests for ultraresearch.py and copilot_fleet.py."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import copilot_fleet as fleet  # noqa: E402
import ultraresearch as ur  # noqa: E402


class TestUltraresearchCore(unittest.TestCase):
    def test_extract_json_handles_fences_and_noise(self) -> None:
        raw = 'Sure! Here you go:\n```json\n{"queries": ["a", "b"], "score": 90}\n```\nDone.'
        parsed = ur.extract_json(raw)
        self.assertEqual(parsed, {"queries": ["a", "b"], "score": 90})

        raw_list = 'Output: [{"claim_id": "C1", "keep": true}] trailing'
        self.assertEqual(ur.extract_json(raw_list), [{"claim_id": "C1", "keep": True}])
        self.assertIsNone(ur.extract_json("not json at all"))

    def test_resolve_stage_config_applies_gemini_neon_defaults_and_overrides(self) -> None:
        models, efforts = ur.resolve_stage_config(
            "gemini-4-neon",
            environ={
                "ULTRARESEARCH_MODEL_PLAN": "gemini-3.8-flash",
                "ULTRARESEARCH_EFFORT_VERIFY": "xhigh",
            },
        )
        self.assertEqual(models["plan"], "gemini-3.8-flash")
        self.assertEqual(models["verify"], "gemini-4-neon")
        self.assertEqual(efforts["plan"], "low")
        self.assertEqual(efforts["verify"], "xhigh")
        self.assertEqual(efforts["synth"], "high")
        with self.assertRaises(ValueError):
            ur.resolve_stage_config("gemini-4-neon", environ={"ULTRARESEARCH_EFFORT_PLAN": "turbo"})

    def test_resolve_lenses_respects_domain_include_and_skip(self) -> None:
        self.assertEqual(ur.resolve_lenses("cs", None, None), ["taxonomy", "datasets", "empirics", "critique", "gaps"])
        self.assertEqual(ur.resolve_lenses("general", None, None), ["taxonomy", "empirics", "critique", "gaps"])
        self.assertEqual(ur.resolve_lenses("cs", "taxonomy,critique", None), ["taxonomy", "critique"])
        self.assertEqual(ur.resolve_lenses("cs", None, "datasets,gaps"), ["taxonomy", "empirics", "critique"])

    def test_mechanical_grounding_rejects_unknown_and_retracted_ids(self) -> None:
        paper_map = {
            "P1": {
                "title": "APIGen: Automated Pipeline for Generating Verifiable Function-Calling Datasets",
                "abstract": "We introduce APIGen with 60,000 verified function-calling examples across 3,673 APIs.",
                "retracted": False,
            },
            "P2": {
                "title": "Retracted Study",
                "abstract": "Retracted content.",
                "retracted": True,
            },
        }
        dataset_map = {
            "D1": {
                "id": "Salesforce/xlam-function-calling-60k",
                "downloads": 12000,
                "likes": 500,
                "licenses": ["cc-by-4.0"],
                "linked_arxiv_ids": ["2406.18518"],
                "tags": ["function-calling"],
            }
        }
        allowed = {"P1", "P2"}

        # Valid claim grounded in P1 + D1 with matching quote and numbers
        ok = ur.check_claim_mechanical_grounding(
            {
                "claim": "APIGen generates 60,000 verified function-calling examples across 3,673 APIs.",
                "paper_ids": ["P1", "D1"],
                "quote": "60,000 verified function-calling examples across 3,673 APIs",
                "quantitative_detail": "60,000 examples, 3,673 APIs",
            },
            paper_map,
            dataset_map,
            allowed,
        )
        self.assertTrue(ok["passed"])
        self.assertEqual(ok["valid_paper_ids"], ["P1"])
        self.assertEqual(ok["valid_dataset_ids"], ["D1"])
        self.assertGreaterEqual(ok["quote_overlap"], 0.8)
        self.assertTrue(ok["numbers_grounded"])

        # Retracted paper P2 must fail mechanical grounding
        retracted = ur.check_claim_mechanical_grounding(
            {
                "claim": "Retracted finding.",
                "paper_ids": ["P2"],
                "quote": "Retracted content",
            },
            paper_map,
            dataset_map,
            allowed,
        )
        self.assertFalse(retracted["passed"])
        self.assertEqual(retracted["reason"], "no_valid_non_retracted_sources")
        self.assertIn("P2(retracted)", retracted["dropped_ids"])

        # Hallucinated ID P99 must fail mechanical grounding
        hallucinated = ur.check_claim_mechanical_grounding(
            {
                "claim": "Hallucinated finding.",
                "paper_ids": ["P99"],
                "quote": "some quote",
            },
            paper_map,
            dataset_map,
            allowed,
        )
        self.assertFalse(hallucinated["passed"])
        self.assertEqual(hallucinated["reason"], "no_valid_non_retracted_sources")
        self.assertIn("P99", hallucinated["dropped_ids"])

    def test_dedupe_claims_merges_lenses_and_keeps_distinct(self) -> None:
        claims = [
            {
                "lens": "taxonomy",
                "claim": "APIGen uses a three-stage verification pipeline for format, execution, and semantics.",
                "paper_ids": ["P1"],
                "quote": "three-stage verification pipeline",
            },
            {
                "lens": "datasets",
                "claim": "APIGen uses a three-stage verification pipeline for format, execution, and semantics!",
                "paper_ids": ["P1", "D1"],
                "quote": "three-stage verification pipeline",
            },
            {
                "lens": "critique",
                "claim": "Synthetic multi-turn tool trajectories often leak benchmark schemas during training.",
                "paper_ids": ["P2"],
                "quote": "leak benchmark schemas",
            },
        ]
        merged = ur._dedupe_claims(claims)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["lenses"], ["taxonomy", "datasets"])
        self.assertEqual(merged[0]["paper_ids"], ["P1", "D1"])

    def test_stage_verify_claims_enforces_deterministic_keep_threshold(self) -> None:
        paper_map = {
            "P1": {
                "title": "ToolBench",
                "abstract": "ToolBench covers 16,464 real-world RESTful APIs from RapidAPI.",
                "retracted": False,
            }
        }
        raw_claims = [
            {
                "lens": "datasets",
                "claim": "ToolBench covers 16,464 RESTful APIs.",
                "paper_ids": ["P1"],
                "quote": "16,464 real-world RESTful APIs",
                "quantitative_detail": "16,464 APIs",
            },
            {
                "lens": "critique",
                "claim": "ToolBench solves all multi-turn agent failures.",
                "paper_ids": ["P1"],
                "quote": "ToolBench covers",
                "quantitative_detail": "",
            },
        ]
        mock_verdicts = json.dumps(
            {
                "verdicts": [
                    {
                        "claim_id": "C1",
                        "keep": True,
                        "score": 92,
                        "revised_claim": "ToolBench covers 16,464 real-world RESTful APIs from RapidAPI.",
                        "verdict_note": "Directly stated in abstract.",
                    },
                    {
                        "claim_id": "C2",
                        "keep": True,  # Even if model says keep=True, score 60 < 75 -> caveated, NOT verified
                        "score": 60,
                        "revised_claim": "ToolBench addresses some multi-turn scenarios.",
                        "verdict_note": "Overgeneralized.",
                    },
                ]
            }
        )
        with mock.patch.object(fleet, "run_copilot", return_value=(mock_verdicts, fleet.OK)):
            res = ur.stage_verify_claims(
                "tool calling datasets",
                raw_claims,
                paper_map,
                {},
                ["P1"],
                keep_threshold=75,
                max_verify=10,
                batch_size=5,
                skip_llm_verify=False,
                model="gemini-4-neon",
                effort="high",
                work_dir="/tmp",
                timeout=30,
                workers=1,
                disable_mcps=[],
                verbose=False,
            )
        self.assertEqual(len(res["verified_claims"]), 1)
        self.assertEqual(res["verified_claims"][0]["claim_id"], "C1")
        self.assertEqual(len(res["caveated_claims"]), 1)
        self.assertEqual(res["caveated_claims"][0]["claim_id"], "C2")
        self.assertEqual(len(res["rejected_claims"]), 0)

    def test_copilot_fleet_command_flags_disable_mcps(self) -> None:
        cmd = fleet.build_cmd(
            "test prompt",
            deny_tools=["bash", "apply_patch"],
            add_dir="/tmp",
            model="gemini-4-neon",
            effort="medium",
            disable_builtin_mcps=True,
            disable_mcp_servers=["azure-mcp", "researchpilot"],
        )
        self.assertIn("--disable-builtin-mcps", cmd)
        self.assertIn("--disable-mcp-server", cmd)
        self.assertIn("azure-mcp", cmd)
        self.assertIn("researchpilot", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("gemini-4-neon", cmd)
        self.assertIn("--reasoning-effort", cmd)
        self.assertIn("medium", cmd)
        self.assertIn("--deny-tool", cmd)
        self.assertIn("bash", cmd)

    def test_cli_dry_run(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "ultraresearch.py"), "tool calling data", "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["topic"], "tool calling data")
        self.assertEqual(data["stage_models"]["verify"], "gemini-4-neon")
        self.assertEqual(data["stage_efforts"]["verify"], "high")

    def test_main_end_to_end_mocked_pipeline_writes_all_artifacts(self) -> None:
        import tempfile

        fake_ret = {
            "raw_identified": 2,
            "snowballed_count": 0,
            "retracted_auto_rejected": 0,
            "papers": [
                {
                    "title": "APIGen: Automated Pipeline for Generating Verifiable Function-Calling Datasets",
                    "authors": ["Zuxin Liu", "Thai Hoang"],
                    "year": 2024,
                    "doi": "10.48550/arXiv.2406.18518",
                    "arxiv_id": "2406.18518",
                    "arxiv_id_base": "2406.18518",
                    "venue": "NeurIPS 2024",
                    "abstract": "We introduce APIGen with 60,000 verified function-calling examples across 3,673 APIs.",
                    "sources": ["arXiv", "HuggingFace"],
                    "cited_by_count": 120,
                    "retracted": False,
                }
            ],
            "datasets": [
                {
                    "id": "Salesforce/xlam-function-calling-60k",
                    "downloads": 50000,
                    "likes": 600,
                    "licenses": ["cc-by-4.0"],
                    "linked_arxiv_ids": ["2406.18518"],
                    "tags": ["function-calling"],
                    "url": "https://huggingface.co/datasets/Salesforce/xlam-function-calling-60k",
                }
            ],
            "gaps": [],
        }
        fake_plan = {
            "queries": ["tool calling dataset generation"],
            "arxiv_categories": ["cs.CL"],
            "dataset_queries": ["tool calling"],
            "subquestions": ["How are verifiable tool-calling datasets generated?"],
            "screening_criteria": "Must focus on synthetic tool-calling dataset generation.",
        }

        def fake_copilot(prompt: str, **kwargs):
            label = kwargs.get("label", "")
            if label == "plan":
                return json.dumps(fake_plan), fleet.OK
            if label == "screen":
                return json.dumps(
                    {
                        "decisions": [{"id": "P1", "decision": "keep", "reason": "Core APIGen paper"}],
                        "deep_read_ids": [],
                    }
                ), fleet.OK
            if label.startswith("lens:"):
                return json.dumps(
                    {
                        "lens": label.split(":", 1)[1],
                        "claims": [
                            {
                                "claim": "APIGen creates 60,000 verified function-calling examples across 3,673 APIs.",
                                "paper_ids": ["P1", "D1"],
                                "quote": "60,000 verified function-calling examples across 3,673 APIs",
                                "quantitative_detail": "60,000 examples, 3,673 APIs",
                                "methods_note": "Three-stage verification",
                                "limitation_note": "Single-turn focus",
                            }
                        ],
                    }
                ), fleet.OK
            if label.startswith("verify:"):
                return json.dumps(
                    {
                        "verdicts": [
                            {
                                "claim_id": "C1",
                                "keep": True,
                                "score": 95,
                                "revised_claim": "APIGen creates 60,000 verified function-calling examples across 3,673 APIs.",
                                "verdict_note": "Exact match to abstract.",
                            }
                        ]
                    }
                ), fleet.OK
            if label == "synth":
                report = (
                    "# Research Synthesis: tool calling\n\n"
                    "## Executive Summary\n"
                    "- APIGen produces 60,000 verified function-calling examples across 3,673 APIs "
                    "(Liu et al., 2024; 10.48550/arXiv.2406.18518).\n"
                    + " " * 250
                )
                return report, fleet.OK
            raise AssertionError(f"Unexpected label: {label}")

        fake_val = {
            "paper": {"title": "APIGen", "cited_by_count": 120, "citation_status": {"counts_available": True, "mentioning": 120}},
            "crossref_metadata": {"retracted": False, "influential_citations": 12},
            "citation_context": {"risk_level": "low"},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            ur.bootstrap_researchpilot()
            out_dir = Path(tmpdir) / "out"
            with (
                mock.patch.object(ur, "stage_retrieve_and_verify", return_value=fake_ret),
                mock.patch.object(fleet, "run_copilot", side_effect=fake_copilot),
                mock.patch("researchpilot.sources.crossref.validate_doi", return_value=fake_val),
                mock.patch(
                    "researchpilot.sources.arxiv.fetch_arxiv_paper_text",
                    return_value={"text": "APIGen full text excerpt with 60,000 examples.", "source_mode": "arxiv_html"},
                ),
                mock.patch(
                    "researchpilot.sources.huggingface.fetch_huggingface_paper",
                    return_value={"linked_datasets": ["Salesforce/xlam-function-calling-60k"]},
                ),
                mock.patch(
                    "researchpilot.sources.openreview.fetch_openreview_reviews",
                    return_value={
                        "forum_id": "Jfg3vw2bjx",
                        "retrieval_mode": "search_reply_fallback",
                        "reviews": [{"rating": 7, "weaknesses": "Single-turn emphasis."}],
                        "meta_reviews": [{"decision": "Accept", "metareview": "Strong benchmark."}],
                    },
                ),
            ):
                rc = ur.main(
                    [
                        "dataset generation for tool calling",
                        "--lenses",
                        "datasets",
                        "--out-dir",
                        str(out_dir),
                        "--verbose",
                        "--strict-audit",
                    ]
                )
            self.assertEqual(rc, 0)
            for fname in ("report.md", "references.bib", "evidence-matrix.md", "thesis-memory.json", "run.json"):
                self.assertTrue((out_dir / fname).exists(), f"Missing artifact {fname}")
            run_data = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run_data["status"], "ok")
            self.assertEqual(run_data["screening"]["hydrated_html"], 1)
            self.assertEqual(run_data["screening"]["hydrated_reviews"], 1)
            self.assertEqual(run_data["audit"]["summary"]["retracted_count"], 0)
            self.assertEqual(run_data["verification"]["verified_count"], 1)


if __name__ == "__main__":
    unittest.main()

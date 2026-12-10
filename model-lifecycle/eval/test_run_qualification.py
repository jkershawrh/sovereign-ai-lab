#!/usr/bin/env python3
"""Unit tests for the qualification runner (stdlib + jsonschema only).

Covers: the deterministic grader, Wilson interval math, endpoint probing
(vLLM /v1 vs OVMS /v3), the full card-building flow against a patched
model seam (success AND failure outcomes — failing numbers must be
written as-is), the sensitive-field scan, and notarization + receipt
validation against an in-process stub ledger that speaks the
are-immutable-ledger REST gateway contract.

Run:  python3 model-lifecycle/eval/test_run_qualification.py -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_qualification as runner
from evalcards_validator import validate_card, validate_receipt

HASH64 = "a" * 64


class StubLedgerHandler(BaseHTTPRequestHandler):
    """Speaks the are-immutable-ledger gateway contract (receipts + verify)."""

    def do_POST(self):
        if self.path != "/api/receipts":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        # Fail-closed branches for negative tests.
        if body.get("input_hash") == "forbidden":
            self._json(200, {"error": "refused"})
            return
        self._json(201, {
            "entry_id": "entry-000123",
            "entry_hash": body["idempotency_key"],  # 64-hex card digest
            "entry_type": body["entry_type"],
            "chain_position": 5,
            "written_ts": 1765300000,
            "input_hash": body["input_hash"],
        })

    def do_GET(self):
        if self.path.startswith("/api/receipts/verify"):
            self._json(200, {"valid": True, "entry_type": runner.ENTRY_TYPE,
                             "chain_position": 5})
        else:
            self._json(404, {"error": "not found"})

    def _json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class StubServingHandler(BaseHTTPRequestHandler):
    """v3-only chat endpoint (200) with v1 returning 404 — the probe order."""

    def do_POST(self):
        if self.path == "/v1/chat/completions":
            self.send_error(404)
            return
        if self.path == "/v3/chat/completions":
            self._ok({"choices": [{"message": {"content": "policy governance"}}]})
            return
        self.send_error(404)

    def _ok(self, payload):
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def _start_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class GraderAndStatsTests(unittest.TestCase):
    def test_grade_overlap_passes_on_reference_match(self):
        reference = "This policy establishes the governance framework for collection and processing of health data"
        quality, overlap = runner.grade(reference, reference, 0.5)
        self.assertEqual(quality, "GREEN")
        self.assertGreaterEqual(overlap, 0.99)

    def test_grade_overlap_fails_on_disjoint_text(self):
        reference = "This policy establishes the governance framework for collection and processing of health data"
        quality, overlap = runner.grade(reference, "completely unrelated words about something else entirely", 0.5)
        self.assertEqual(quality, "RED")
        self.assertLess(overlap, 0.5)

    def test_grade_short_tokens_ignored(self):
        quality, _ = runner.grade("the cat and dog policy framework established", "a b c d e f g", 0.5)
        self.assertEqual(quality, "RED")

    def test_wilson_matches_known_reference_values(self):
        # Standard Wilson 95% (z=1.96). Reference values verified by hand
        # against the formula (p̂ + z²/2n ± z·√(p̂(1-p̂)/n + z²/4n²))/(1+z²/n):
        # 3/4 -> center 0.6275, half 0.3269; 0/10 -> upper 0.2776 is the
        # well-known Wilson bound (vs the rule-of-three 0.30).
        # NOTE: the pinned eval-cards *fixture* card quotes 3/4 as
        # [0.3995, 0.9365], which does not correspond to any standard
        # interval — fixture cards are validity examples (placeholder
        # digests), not statistical references.
        low, high = runner.wilson_95(3, 4)
        self.assertAlmostEqual(low, 0.3006, delta=0.001)
        self.assertAlmostEqual(high, 0.9544, delta=0.001)

    def test_wilson_boundaries(self):
        self.assertEqual(runner.wilson_95(0, 0), [0.0, 1.0])
        low, high = runner.wilson_95(0, 10)
        self.assertEqual(low, 0.0)
        self.assertAlmostEqual(high, 0.2776, delta=0.001)


class ForbiddenKeyTests(unittest.TestCase):
    def test_scan_finds_nested_forbidden_key(self):
        card = {"systems": [{"scope": "x", "scaffold": {"adapter": "a"}},
                            {"notes": {"prompt": "hello"}}]}
        found = runner.find_forbidden_key(card)
        self.assertEqual(found, "card.systems[1].notes.prompt")

    def test_scan_clean_card(self):
        self.assertIsNone(runner.find_forbidden_key(
            {"systems": [{"scope": "x"}], "limits": "none"}))


class ProbeTests(unittest.TestCase):
    def test_probe_prefers_v1_when_present_v3_when_not(self):
        server, base = _start_server(StubServingHandler)
        try:
            self.assertEqual(runner.probe_chat_path(base, "m", 5), "/v3/chat/completions")
        finally:
            server.shutdown()

    def test_probe_returns_none_when_unreachable(self):
        self.assertIsNone(runner.probe_chat_path("http://127.0.0.1:1", "m", 2))


class FullFlowTests(unittest.TestCase):
    """Drive main() with a patched model seam and a temp output dir."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_output = runner.OUTPUT_DIR
        runner.OUTPUT_DIR = Path(self._tmp.name)
        # Seed with the repo's fixture results.json, as in production.
        fixture = Path(__file__).parent / "output" / "results.json"
        (runner.OUTPUT_DIR / "results.json").write_text(fixture.read_text())
        self._cases = runner.load_cases(0)
        self._by_question = {c["question"]: c for c in self._cases}
        self._old_chat = runner.chat
        self._old_probe = runner.probe_chat_path
        # The model seam is patched, so probing a live endpoint is skipped.
        runner.probe_chat_path = lambda *a, **k: "/v1/chat/completions"

    def tearDown(self):
        runner.chat = self._old_chat
        runner.probe_chat_path = self._old_probe
        runner.OUTPUT_DIR = self._old_output
        self._tmp.cleanup()

    def _patch_chat_echo_reference(self):
        def fake_chat(base_url, chat_path, model, question, excerpt,
                      max_tokens, timeout):
            reference = self._by_question[question]["reference"]
            record = {"outcome": "completed", "latency_ms": 12,
                      "http_status": 200,
                      "response_sha256": runner.digest(reference),
                      "response_chars": len(reference)}
            return record, reference
        runner.chat = fake_chat

    def _patch_chat_failures(self):
        def fake_chat(base_url, chat_path, model, question, excerpt,
                      max_tokens, timeout):
            record = {"outcome": "completed", "latency_ms": 12,
                      "http_status": 200,
                      "response_sha256": runner.digest("no idea"),
                      "response_chars": 7}
            return record, "completely unrelated answer text"
        runner.chat = fake_chat

    def test_success_flow_produces_valid_card_and_measured_results(self):
        self._patch_chat_echo_reference()
        ledger_server, ledger_url = _start_server(StubLedgerHandler)
        try:
            code = runner.main([
                "--endpoint", "http://127.0.0.1:1",  # chat is patched; probe not used
                "--ledger-api", ledger_url,
                "-k", "2", "--max-cases", "3",
            ])
            self.assertEqual(code, 0)

            card = json.loads((runner.OUTPUT_DIR / "evaluation-card.json").read_text())
            self.assertEqual(validate_card(card), [])
            system = card["systems"][0]
            self.assertEqual(system["evidence_label"], "LIVE")
            self.assertEqual(system["pass_all_k"]["value"], 1.0)
            self.assertEqual(system["pass_all_k"]["k"], 2)
            self.assertTrue(system["reliability_claimable"])
            self.assertEqual(system["gates"]["sovereign_policy_qa"], "GREEN")
            self.assertFalse(card["verdict"]["authorizes_execution"])

            receipt = json.loads((runner.OUTPUT_DIR / "evalcard-receipt.json").read_text())
            self.assertEqual(validate_receipt(receipt, card=card), [])
            self.assertEqual(receipt["chain_position"], 5)
            self.assertEqual(receipt["hash_version"],
                             runner.LEDGER_HASH_VERSION_FALLBACK)

            results = json.loads((runner.OUTPUT_DIR / "results.json").read_text())
            self.assertEqual(results["results"]["sovereign_policy_qa"]["acc"], 1.0)
            self.assertEqual(
                results["provenance"]["sovereign_policy_qa"]["source"],
                "qualification-run")
            self.assertEqual(
                results["provenance"]["mmlu"]["source"], "fixture")
            self.assertTrue(results["simulated"])  # other benchmarks still fixtures
            self.assertEqual(results["eval_card"]["chain_position"], 5)
        finally:
            ledger_server.shutdown()

    def test_failure_flow_writes_failing_numbers_as_is(self):
        self._patch_chat_failures()
        code = runner.main([
            "--endpoint", "http://127.0.0.1:1",
            "--ledger-api", "http://127.0.0.1:1",
            "-k", "2", "--max-cases", "3", "--no-notarize",
        ])
        self.assertEqual(code, 0)
        card = json.loads((runner.OUTPUT_DIR / "evaluation-card.json").read_text())
        self.assertEqual(validate_card(card), [])
        system = card["systems"][0]
        self.assertEqual(system["pass_all_k"]["value"], 0.0)
        self.assertEqual(system["gates"]["sovereign_policy_qa"], "RED")
        self.assertEqual(card["verdict"]["quality"], "failed")
        results = json.loads((runner.OUTPUT_DIR / "results.json").read_text())
        self.assertEqual(results["results"]["sovereign_policy_qa"]["acc"], 0.0)

    def test_dry_run_skips_receipt(self):
        self._patch_chat_echo_reference()
        code = runner.main([
            "--endpoint", "http://127.0.0.1:1",
            "--ledger-api", "http://127.0.0.1:1",
            "-k", "2", "--max-cases", "2", "--no-notarize",
        ])
        self.assertEqual(code, 0)
        self.assertFalse((runner.OUTPUT_DIR / "evalcard-receipt.json").exists())

    def test_plan_digest_freezes_case_content(self):
        plan = {"cases": [{"question": "q", "reference": "r"}], "k": 2}
        binding = runner.digest(plan)
        self.assertEqual(binding, runner.digest({"k": 2, "cases": [
            {"question": "q", "reference": "r"}]}))

    def test_no_forbidden_keys_in_artifacts(self):
        self._patch_chat_echo_reference()
        ledger_server, ledger_url = _start_server(StubLedgerHandler)
        try:
            runner.main(["--endpoint", "http://unused",
                         "--ledger-api", ledger_url,
                         "-k", "2", "--max-cases", "2"])
            for name in ("evaluation-card.json", "qualification-measured.json"):
                artifact = json.loads((runner.OUTPUT_DIR / name).read_text())
                self.assertIsNone(runner.find_forbidden_key(artifact),
                                  f"forbidden key leaked into {name}")
        finally:
            ledger_server.shutdown()


class NotarizeTests(unittest.TestCase):
    def test_receipt_validation_binding(self):
        receipt = {
            "schema_version": "fabric.evalcard-receipt/v1",
            "card_sha256": HASH64,
            "correlation_id": "src",
            "entry_id": "e1",
            "entry_hash": HASH64,
            "entry_type": "fabric.evaluation-card.v1",
            "chain_position": 5,
            "written_ts": 1765300000,
            "input_hash": HASH64,
            "hash_version": "ARE_LEDGER_ENTRY_HASH_V2",
        }
        card = {"card_sha256": HASH64}
        self.assertEqual(validate_receipt(receipt, card=card), [])
        mismatch = dict(receipt, card_sha256="b" * 64)
        self.assertTrue(validate_receipt(mismatch, card=card))


if __name__ == "__main__":
    unittest.main(verbosity=2)

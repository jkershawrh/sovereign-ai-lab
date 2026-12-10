#!/usr/bin/env python3
"""Real model-qualification runner producing an eval-cards evaluation card.

Replaces the placeholder benchmark stage when a served model is
reachable: it runs a repeated-trial, document-grounded policy-QA
qualification against the actual serving endpoint, grades the trials
deterministically, computes repeated-run reliability (single-attempt
rate, pass@k, pass-all-k with Wilson 95% intervals), emits a schema-
conformant evaluation card (fabric.evaluation-card/v1) with its
construct statement, validates it against the pinned eval-cards
schemas, notarizes the card's exact bytes into the sovereign-ai-lab
immutable ledger, verifies the returned proof receipt against the
chain, and rewrites output/results.json with the MEASURED metrics.

Honesty rules inherited from the eval-cards standard:
  - per-trial outcomes include failures; nothing is averaged away,
  - reliability is only claimable with k >= 2 and no incomplete trials,
  - the card never authorizes execution,
  - the grader is fully disclosed and deterministic,
  - a measurement that fails the threshold gate FAILS the gate —
    failing numbers are written as-is.

Sole change to results.json is the measured metric; the remaining
benchmarks keep their fixture values and the provenance map says so.

Fail-closed: any validation, notarization or receipt-verification
failure exits non-zero WITHOUT writing a new results.json.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evalcards_validator import (  # noqa: E402
    canonical,
    digest,
    validate_card,
    validate_receipt,
)

ENTRY_TYPE = "fabric.evaluation-card.v1"
RECEIPT_SCHEMA_VERSION = "fabric.evalcard-receipt/v1"
SOURCE_ID = "sovereign-ai-lab/model-lifecycle/eval"
AGENT_ID = "model-lifecycle/eval/run_qualification.py"
# Hash-scheme constant of the pinned are-immutable-ledger (see
# ledger/are-immutable-ledger/src/crypto/mod.rs). Used only when the
# REST gateway response does not carry hash_version; prefer the server
# value when present.
LEDGER_HASH_VERSION_FALLBACK = "ARE_LEDGER_ENTRY_HASH_V2"

EVAL_DIR = Path(__file__).resolve().parent
MODEL_LIFECYCLE_DIR = EVAL_DIR.parent
REPO_ROOT = MODEL_LIFECYCLE_DIR.parent
OUTPUT_DIR = EVAL_DIR / "output"

# Same refusal set as the eval-cards MCP server (`FORBIDDEN_KEYS`).
FORBIDDEN_KEYS = {
    "api_key", "authorization", "completion", "credential",
    "model_api_key", "password", "prompt", "secret", "token",
}


# ── small HTTP helpers (stdlib only) ────────────────────────────────────────

def _post_json(url: str, payload: dict, timeout: int) -> tuple[int, object]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = body[:400]
        return e.code, parsed
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, {}


def _get_json(url: str, timeout: int) -> tuple[int, object]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except json.JSONDecodeError:
            return e.code, {}
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, {}


# ── case loading and deterministic grading ──────────────────────────────────

def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) >= 4}


def load_cases(max_cases: int) -> list[dict]:
    """Build grounded cases from the synth QA pairs + ingested doc texts."""
    qa_path = MODEL_LIFECYCLE_DIR / "synth" / "output" / "synthetic-qa.jsonl"
    ingest_dir = MODEL_LIFECYCLE_DIR / "ingest" / "output"
    records = [json.loads(line) for line in qa_path.read_text().splitlines() if line.strip()]
    if max_cases > 0:
        records = records[:max_cases]

    docs: dict[str, str] = {}
    for record in records:
        source = record.get("source", "")
        if source and source not in docs:
            doc_path = ingest_dir / f"{source}.json"
            docs[source] = (json.loads(doc_path.read_text())["text"]
                            if doc_path.exists() else "")

    cases = []
    for i, record in enumerate(records):
        question = record["question"]
        reference = record["answer"]
        source = record.get("source", "unknown")
        doc = docs.get(source, "")
        # Locate the reference inside the source document and take a
        # centered excerpt so the trial is document-grounded, not closed-book.
        norm_doc = _normalize_ws(doc)
        probe = _normalize_ws(reference)[:80]
        idx = norm_doc.find(probe) if probe else -1
        if idx >= 0:
            start = max(0, idx - 400)
            excerpt = norm_doc[start:start + 1200]
            located = True
        else:  # deterministic fallback, still frozen into the plan
            excerpt = norm_doc[:1200]
            located = False
        cases.append({
            "case_id": f"case-{i:03d}",
            "question": question,
            "reference": reference,
            "source": source,
            "excerpt": excerpt,
            "excerpt_located": located,
        })
    return cases


def grade(reference: str, response: str, overlap_min: float) -> tuple[str, float]:
    """Deterministic grading: content-word overlap against the reference.

    Disclosed in the card's grading basis; no model review, no leniency,
    no partial credit beyond the overlap threshold.
    """
    ref_tokens = _tokens(reference)
    if not ref_tokens:
        return "RED", 0.0
    overlap = len(ref_tokens & _tokens(response)) / len(ref_tokens)
    return ("GREEN" if overlap >= overlap_min else "RED"), round(overlap, 4)


# ── statistics ───────────────────────────────────────────────────────────────

def wilson_95(passed: int, total: int, z: float = 1.96) -> list[float]:
    if total <= 0:
        return [0.0, 1.0]
    p = passed / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


# ── sensitive-field scan (mirrors the eval-cards notary) ────────────────────

def find_forbidden_key(value, path: str = "card"):
    if isinstance(value, dict):
        for key, nested in value.items():
            if key.lower() in FORBIDDEN_KEYS:
                return f"{path}.{key}"
            found = find_forbidden_key(nested, f"{path}.{key}")
            if found:
                return found
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            found = find_forbidden_key(nested, f"{path}[{index}]")
            if found:
                return found
    return None


# ── model invocation ────────────────────────────────────────────────────────

def probe_chat_path(base_url: str, model: str, timeout: int) -> str | None:
    """vLLM serves /v1/chat/completions, OVMS serves /v3 — probe both.

    status 0 means the endpoint is unreachable and 404 means the path is
    absent; any other response proves the path exists (a 400/500 is a
    live server, not a missing route)."""
    for path in ("/v1/chat/completions", "/v3/chat/completions"):
        status, _ = _post_json(
            f"{base_url}{path}",
            {"model": model,
             "messages": [{"role": "user", "content": "ping"}],
             "max_tokens": 1},
            timeout,
        )
        if status not in (0, 404):
            return path
    return None


def chat(base_url: str, chat_path: str, model: str, question: str,
         excerpt: str, max_tokens: int, timeout: int) -> tuple[dict, str | None]:
    """One LIVE trial.

    Returns (trial record, transient response text). The response text is
    returned only so the caller can grade it at trial time; only its
    digest is recorded in the measured report.
    """
    started = time.monotonic()
    status, body = _post_json(
        f"{base_url}{chat_path}",
        {"model": model,
         "messages": [{
             "role": "user",
             "content": (
                 "Answer the question using only the excerpt below. "
                 "Answer in one or two sentences.\n\n"
                 f"Excerpt:\n{excerpt}\n\nQuestion: {question}"
             ),
         }],
         "max_tokens": max_tokens},
        timeout,
    )
    latency_ms = round((time.monotonic() - started) * 1000)
    if status != 200 or not isinstance(body, dict):
        return ({"outcome": "incomplete", "latency_ms": latency_ms,
                 "http_status": int(status), "overlap": 0.0}, None)
    try:
        response = body["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ({"outcome": "incomplete", "latency_ms": latency_ms,
                 "http_status": status, "overlap": 0.0}, None)
    return ({
        "outcome": "completed",
        "latency_ms": latency_ms,
        "http_status": status,
        "response_sha256": digest(response),
        "response_chars": len(response),
    }, response)


# ── card assembly ───────────────────────────────────────────────────────────

def procedure_revision() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=5,
        ).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def build_construct_sidecar(k: int, overlap_min: float) -> dict:
    return {
        "schema_version": "fabric.construct-statement/v1",
        "workload": "sovereign-ai-lab/granite-policy-qa",
        "statement": (
            "Whether the served model can answer grounded questions about "
            f"committed jurisdiction-policy documents consistently across {k} "
            "independent trials per case, with the source excerpt supplied "
            "in context."
        ),
        "metric": (
            "Per-trial deterministic content-word overlap against frozen "
            "reference answers (GREEN at overlap >= "
            f"{overlap_min}); case reliability reported as pass-all-{k} "
            "with Wilson 95% intervals."
        ),
        "gaming_analysis": (
            "Questions embed a prefix of their reference answers and every "
            "case derives from three documents that also seeded the "
            "synthetic pipeline, so verbatim copying or memorization can "
            "pass without comprehension; the metric therefore measures "
            "grounded-answering consistency on this closed suite, not "
            "general policy understanding, and must not be generalized."
        ),
    }


def build_card(cases, trials, plan, measured_sha, threshold,
               model, k, chat_path, timeout, timeout_grader) -> dict:
    case_results = {}
    for case in cases:
        case_trials = [t for t in trials if t["case_id"] == case["case_id"]]
        successes = sum(
            1 for t in case_trials
            if t.get("outcome") == "completed" and t.get("quality") == "GREEN"
        )
        case_results[case["case_id"]] = (successes, len(case_trials))

    successful_trials = sum(1 for t in trials
                            if t.get("outcome") == "completed" and t.get("quality") == "GREEN")
    total_trials = len(trials)
    incomplete = sum(1 for t in trials if t.get("outcome") != "completed")
    n_cases = len(case_results)
    pass_at_k = sum(1 for (s, n) in case_results.values() if s >= 1)
    pass_all = sum(1 for (s, n) in case_results.values() if n > 0 and s == n)
    claimable = (k >= 2 and incomplete == 0)

    latencies = [t["latency_ms"] for t in trials if t.get("outcome") == "completed"]

    if claimable:
        reliability_note = (
            f"{n_cases} cases x k={k} live trials, no incomplete trials; "
            "consistency is claimable within the suite limits above."
        )
    else:
        reasons = []
        if k < 2:
            reasons.append(f"k={k} is below the k>=2 consistency floor")
        if incomplete:
            reasons.append(f"{incomplete} incomplete trials")
        reliability_note = (
            "Reliability is not claimable: " + "; ".join(reasons) + "."
        )

    gate_color = "GREEN" if (n_cases and pass_all / n_cases >= threshold) else "RED"
    overall = ("GREEN" if gate_color == "GREEN" and claimable
               else "AMBER" if gate_color == "GREEN" else "RED")

    construct_sidecar = build_construct_sidecar(k, timeout_grader["overlap_min"])
    construct_sha = digest(construct_sidecar)

    card = {
        "schema_version": "fabric.evaluation-card/v1",
        "issued_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mode": "workload-pipeline",
        "construct": {
            "statement": construct_sidecar["statement"],
            "metric": construct_sidecar["metric"],
            "gaming_analysis": construct_sidecar["gaming_analysis"],
            "construct_sha256": construct_sha,
        },
        "evaluation": {
            "source_schema_version": "sovereign-ai-lab.qualification/v1",
            "source_id": SOURCE_ID,
            "binding_sha256": plan["binding_sha256"],
            "measured_sha256": measured_sha,
            "split": "development",
        },
        "systems": [{
            "system_id": model,
            "scaffold": {
                "adapter": "sovereign-ai-lab/eval-qualification",
                "procedure_revision": procedure_revision(),
            },
            "model_binding": {
                "candidate_kind": "served-model",
                "profile_sha256": digest({
                    "model": model, "k": k,
                    "overlap_min": timeout_grader["overlap_min"],
                    "max_tokens": timeout_grader["max_tokens"],
                }),
            },
            "evidence_label": "LIVE",
            "repetition": {
                "trials_per_case": k,
                "case_count": n_cases,
                "total_trials": total_trials,
                "incomplete_trials": incomplete,
            },
            "single_attempt_rate": {
                "value": round(successful_trials / total_trials, 4) if total_trials else 0.0,
                "passed": successful_trials,
                "total": total_trials,
                "wilson_95": wilson_95(successful_trials, total_trials),
            },
            "pass_at_k": {
                "value": round(pass_at_k / n_cases, 4) if n_cases else 0.0,
                "passed": pass_at_k,
                "total": n_cases,
                "wilson_95": wilson_95(pass_at_k, n_cases),
            },
            "pass_all_k": {
                "value": round(pass_all / n_cases, 4) if n_cases else 0.0,
                "passed": pass_all,
                "total": n_cases,
                "k": k,
                "wilson_95": wilson_95(pass_all, n_cases),
            },
            "reliability_claimable": claimable,
            "reliability_note": reliability_note,
            "performance": {
                "latency": {
                    "unit": "milliseconds",
                    "mean": round(sum(latencies) / len(latencies)) if latencies else 0,
                    "max": max(latencies) if latencies else 0,
                },
                "model_calls": total_trials,
                "deadline": {"unit": "seconds", "value": timeout},
            },
            "gates": {
                "sovereign_policy_qa": gate_color,
                "consistency_evidence": "GREEN" if claimable else "AMBER",
            },
            "color": overall,
            "scope": (
                f"Grounded policy-QA on {n_cases} frozen cases from three "
                "committed synthetic jurisdiction documents; serving path "
                f"{chat_path}."
            ),
        }],
        "uncertainty": {
            "method": "Wilson score interval (z=1.96) on binomial outcomes",
            "judge_error_included": False,
            "grading_basis": [
                "deterministic content-word overlap (tokens >= 4 chars, case-"
                "insensitive) against frozen reference answers",
                f"GREEN threshold at overlap >= {timeout_grader['overlap_min']}",
                "no model review, no human grading, retries or partial credit",
            ],
            "notes": (
                "Reference sentences originate from the same synthetic "
                "pipeline that would train the model, so grader reference "
                "error and suite contamination are unquantified; treat the "
                "measure as a grounded-serving consistency check only."
            ),
        },
        "holdout_policy": {
            "split": "development",
            "case_origins": ["model-lifecycle/synth (synthetic)"],
            "statement": (
                "No true holdout exists: questions, excerpts and references "
                "are generated from the same committed documents used for "
                "synthetic training data. Declared development split does "
                "not establish non-contamination."
            ),
        },
        "verdict": {
            "color": overall,
            "quality": ("passed" if gate_color == "GREEN" else "failed"),
            "authorizes_execution": False,
        },
        "limits": (
            "Single served model, single endpoint, one deterministic grader, "
            f"{n_cases} closed-suite cases; results do not support claims "
            "beyond grounded answering on this suite, and a receipt proves "
            "recording of these bytes only — never claim truth."
        ),
    }
    card["card_sha256"] = digest(
        {key: value for key, value in card.items() if key != "card_sha256"}
    )
    metrics_summary = {
        "single_attempt_rate": card["systems"][0]["single_attempt_rate"],
        "pass_at_k": card["systems"][0]["pass_at_k"],
        "pass_all_k": card["systems"][0]["pass_all_k"],
        "incomplete_trials": incomplete,
        "reliability_claimable": claimable,
        "gate_color": gate_color,
        "overall_color": overall,
    }
    return card, construct_sidecar, metrics_summary


# ── notarization ────────────────────────────────────────────────────────────

def notarize(card: dict, ledger_api: str, timeout: int) -> dict:
    body = {
        "entry_type": ENTRY_TYPE,
        "agent_id": AGENT_ID,
        "content": canonical(card).decode("utf-8"),
        "content_type": "application/json",
        "source_id": "sovereign-ai-lab",
        "correlation_id": card["evaluation"]["source_id"],
        "idempotency_key": card["card_sha256"],
        "input_hash": card["card_sha256"],
    }
    status, resp = _post_json(f"{ledger_api}/api/receipts", body, timeout)
    if status not in (200, 201) or not isinstance(resp, dict):
        raise RuntimeError(f"notarization failed: HTTP {status}: {str(resp)[:300]}")
    receipt = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "card_sha256": card["card_sha256"],
        "correlation_id": body["correlation_id"],
        "entry_id": resp["entry_id"],
        "entry_hash": resp["entry_hash"],
        "entry_type": ENTRY_TYPE,
        "chain_position": int(resp["chain_position"]),
        "written_ts": int(resp["written_ts"]),
        "input_hash": resp.get("input_hash") or card["card_sha256"],
        # The REST gateway does not currently expose the receipt's
        # hash_version field; fall back to the pinned ledger constant.
        "hash_version": resp.get("hash_version") or LEDGER_HASH_VERSION_FALLBACK,
    }
    errors = validate_receipt(receipt, card=card)
    if errors:
        raise RuntimeError(f"receipt does not conform: {errors}")
    # Verify the proof against the chain — a receipt is a claim until then.
    status, proof = _get_json(
        f"{ledger_api}/api/receipts/verify?hash={receipt['entry_hash']}&type={ENTRY_TYPE}",
        timeout,
    )
    if status != 200 or not isinstance(proof, dict) or proof.get("valid") is not True:
        raise RuntimeError(
            f"receipt verification against the chain failed: {str(proof)[:300]}")
    return receipt


# ── main ────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=os.environ.get(
        "EVAL_ENDPOINT", "http://localhost:8000"))
    parser.add_argument("--model", default=os.environ.get("EVAL_MODEL", "granite-3.2-sovereign"))
    parser.add_argument("-k", type=int, default=int(os.environ.get("EVAL_K", "3")))
    parser.add_argument("--max-cases", type=int,
                        default=int(os.environ.get("EVAL_MAX_CASES", "0")),
                        help="limit case count (0 = all)")
    parser.add_argument("--timeout", type=int,
                        default=int(os.environ.get("EVAL_TIMEOUT_SECONDS", "120")),
                        help="per-trial deadline in seconds")
    parser.add_argument("--overlap-min", type=float,
                        default=float(os.environ.get("EVAL_OVERLAP_MIN", "0.5")),
                        help="GREEN threshold for reference word overlap")
    parser.add_argument("--ledger-api", default=os.environ.get(
        "LEDGER_API", "http://localhost:28099"))
    parser.add_argument("--no-notarize", action="store_true",
                        help="produce and validate the card without notarizing")
    args = parser.parse_args(argv)

    thresholds = json.loads((EVAL_DIR / "thresholds.json").read_text())
    policy_threshold = float(thresholds["sovereign_policy_qa"]["threshold"])

    # 1-2. Load cases and freeze the qualification plan.
    cases = load_cases(args.max_cases)
    if not cases:
        print("ERROR: no qualification cases available")
        return 1
    plan = {
        "cases": [{"case_id": c["case_id"], "question": c["question"],
                   "excerpt": c["excerpt"], "reference": c["reference"],
                   "source": c["source"]} for c in cases],
        "k": args.k,
        "model": args.model,
        "grading": {"min_token_len": 4, "overlap_min": args.overlap_min},
        "max_tokens": 200,
    }
    plan["binding_sha256"] = digest(plan)
    print(f"Plan frozen: {len(cases)} cases x k={args.k} "
          f"(binding {plan['binding_sha256'][:16]}...)")

    # 3. Probe the serving endpoint (vLLM /v1 or OVMS /v3).
    chat_path = probe_chat_path(args.endpoint, args.model, min(args.timeout, 30))
    if chat_path is None:
        print(f"ERROR: no chat endpoint found under {args.endpoint} (/v1, /v3)")
        return 1
    print(f"Serving endpoint: {args.endpoint}{chat_path} (model {args.model})")

    # 4. Run the trials — LIVE, failures kept visible.
    trials = []
    grader_cfg = {"overlap_min": args.overlap_min, "max_tokens": plan["max_tokens"]}
    for case in cases:
        for trial_index in range(args.k):
            record, response_text = chat(
                args.endpoint, chat_path, args.model, case["question"],
                case["excerpt"], plan["max_tokens"], args.timeout)
            record["case_id"] = case["case_id"]
            record["trial_index"] = trial_index
            if response_text is None:
                record["quality"] = "RED"
                record["overlap"] = 0.0
            else:
                record["quality"], record["overlap"] = grade(
                    case["reference"], response_text, args.overlap_min)
            trials.append(record)
            mark = "✓" if record["quality"] == "GREEN" else "✗"
            print(f"  {case['case_id']} trial {trial_index + 1}/{args.k}: "
                  f"{mark} {record['quality']} (overlap {record['overlap']}) "
                  f"[{record['latency_ms']} ms]")

    incomplete = sum(1 for t in trials if t.get("outcome") != "completed")
    completed_latencies = [t["latency_ms"] for t in trials if t.get("outcome") == "completed"]

    # 5. Freeze the measured report.
    measured = {
        "trials": trials,
        "chat_path": chat_path,
        "endpoint": args.endpoint,
        "k": args.k,
        "model": args.model,
    }
    measured_sha = digest(measured)
    print(f"Measured report frozen: {measured_sha[:16]}... "
          f"({len(trials)} trials, {incomplete} incomplete)")

    # 6-9. Build the card + construct sidecar.
    card, construct_sidecar, summary = build_card(
        cases, trials, plan, measured_sha, policy_threshold,
        args.model, args.k, chat_path, args.timeout, grader_cfg,
    )

    forbidden = find_forbidden_key(card)
    if forbidden:
        print(f"ERROR: sensitive-content field is prohibited: {forbidden}")
        return 1
    errors = validate_card(card)
    if errors:
        print(f"ERROR: card does not conform to the pinned schema: {errors}")
        return 1
    print(f"Evaluation card valid: {card['card_sha256'][:16]}...")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "evaluation-card.json").write_text(json.dumps(card, indent=2) + "\n")
    (OUTPUT_DIR / "construct-statement.json").write_text(json.dumps(construct_sidecar, indent=2) + "\n")
    (OUTPUT_DIR / "qualification-measured.json").write_text(json.dumps(measured, indent=2) + "\n")

    # 10. Notarize into the sovereign ledger and verify the receipt.
    receipt = None
    if args.no_notarize:
        print("Skipping notarization (--no-notarize)")
    else:
        try:
            receipt = notarize(card, args.ledger_api, 15)
        except RuntimeError as e:
            print(f"ERROR: {e}")
            print("Notarization is part of the qualification — failing closed."
                  " No results.json was rewritten. Start the ledger and re-run.")
            return 1
        (OUTPUT_DIR / "evalcard-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        print(f"Notarized: entry {receipt['entry_id']} "
              f"hash {receipt['entry_hash'][:16]}... "
              f"chain position {receipt['chain_position']}")

    # 11. Rewrite results.json with the MEASURED metric (others keep
    #     their fixture values; provenance says which is which).
    results_path = OUTPUT_DIR / "results.json"
    results = json.loads(results_path.read_text()) if results_path.exists() else {
        "results": {}, "config": {}}
    results.setdefault("results", {})
    results["results"]["sovereign_policy_qa"] = {
        "acc": card["systems"][0]["pass_all_k"]["value"],
        "n": card["systems"][0]["repetition"]["case_count"],
        "k": args.k,
    }
    provenance = {
        name: ({"source": "qualification-run",
                "card_sha256": card["card_sha256"],
                "metric": "pass_all_k"}
               if name == "sovereign_policy_qa" else {"source": "fixture"})
        for name in results["results"]
    }
    fixture_count = sum(1 for p in provenance.values() if p["source"] == "fixture")
    results["config"] = {
        "model": args.model,
        "endpoint": args.endpoint,
        "chat_path": chat_path,
        "k": args.k,
    }
    results["simulated"] = fixture_count > 0
    results["provenance"] = provenance
    results["note"] = (
        "sovereign_policy_qa measured by run_qualification.py "
        f"({'notarized receipt ' + receipt['entry_hash'][:12] if receipt else 'NOT notarized'}); "
        f"{fixture_count} remaining metric(s) are demo fixtures."
    )
    if receipt:
        results["eval_card"] = {
            "card_sha256": card["card_sha256"],
            "receipt_entry_hash": receipt["entry_hash"],
            "chain_position": receipt["chain_position"],
            "evidence_label": "LIVE",
        }
    results_path.write_text(json.dumps(results, indent=2) + "\n")

    # 12. Management-readable summary.
    sar = summary["single_attempt_rate"]
    pak = summary["pass_at_k"]
    pall = summary["pass_all_k"]
    print()
    print("=" * 62)
    print("  QUALIFICATION SUMMARY")
    print("=" * 62)
    print(f"  single_attempt_rate {sar['value']:.2f}  "
          f"({sar['passed']}/{sar['total']})  95% CI [{sar['wilson_95'][0]:.2f}, {sar['wilson_95'][1]:.2f}]")
    print(f"  pass@k              {pak['value']:.2f}  "
          f"({pak['passed']}/{pak['total']} cases)")
    print(f"  pass-all-{args.k}           {pall['value']:.2f}  "
          f"({pall['passed']}/{pall['total']} cases)  "
          f"95% CI [{pall['wilson_95'][0]:.2f}, {pall['wilson_95'][1]:.2f}]")
    print(f"  incomplete trials   {summary['incomplete_trials']}")
    print(f"  reliability_claimable {summary['reliability_claimable']}")
    print(f"  gate (sovereign_policy_qa >= {policy_threshold}) "
          f"[thresholds.json]: {summary['gate_color']}")
    print(f"  card verdict: {card['verdict']['color']} "
          f"(quality: {card['verdict']['quality']})")
    if completed_latencies:
        print(f"  latency mean/max   "
              f"{round(sum(completed_latencies) / len(completed_latencies))}/"
              f"{max(completed_latencies)} ms over {len(completed_latencies)} completed trials")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

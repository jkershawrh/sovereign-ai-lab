#!/usr/bin/env python3
import datetime
import hashlib
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
ATTESTATION_REPORT = REPO_ROOT / "infra" / "tdx" / "attestation-report.json"

BASE_DIR = Path(__file__).resolve().parent
MODEL_LIFECYCLE_DIR = BASE_DIR.parent
EVAL_DIR = MODEL_LIFECYCLE_DIR / "eval"
sys.path.insert(0, str(EVAL_DIR))

from benchmark_utils import evaluate_all

LEDGER_API = os.environ.get("LEDGER_API", "http://localhost:28099")

eval_results = json.loads((EVAL_DIR / "output" / "results.json").read_text())
thresholds = json.loads((EVAL_DIR / "thresholds.json").read_text())
benchmarks = evaluate_all(thresholds, eval_results)

synth_path = MODEL_LIFECYCLE_DIR / "synth" / "output" / "synthetic-qa.jsonl"
record_count = sum(1 for _ in open(synth_path)) if synth_path.exists() else 0

aibom = {
    "aibom_version": "1.0",
    "generated_at": datetime.datetime.utcnow().isoformat() + "Z",
    "model": {
        "name": "sovereign-granite-2b-instruct",
        "version": "1.0.0",
        "base_model": {
            "name": "ibm-granite/granite-3.2-2b-instruct",
            "source": "https://huggingface.co/ibm-granite/granite-3.2-2b-instruct",
            "license": "Apache-2.0",
        },
        "adaptation": {
            "method": "LoRA SFT (PEFT + trl) — see model-lifecycle/train/run.sh",
            "training_data_sources": [{
                "name": "synthetic-sovereign-docs",
                "description": "Synthetic QA pairs from jurisdiction-local documents",
                "generation_method": "vLLM QA generation with extractive fallback — model-lifecycle/synth/run.sh",
                "jurisdiction": "in-jurisdiction",
                "pii_screened": True,
                "records": record_count,
            }],
            "training_environment": {
                "platform": "sovereign-ai-lab single node",
                "node_type": "Intel Xeon TDX",
                "in_jurisdiction": True,
            },
        },
        "evaluation": {
            "framework": "sovereign lab threshold gates (check-thresholds.py over threshold fixtures)",
            "benchmarks": benchmarks,
            "all_pass": all(b["pass"] for b in benchmarks),
            "simulated": bool(eval_results.get("simulated", False)),
        },
    },
}

if ATTESTATION_REPORT.exists():
    att_bytes = ATTESTATION_REPORT.read_bytes()
    att_hash = hashlib.sha256(att_bytes).hexdigest()
    aibom["model"]["adaptation"]["training_environment"]["attestation_hash"] = att_hash
    print(f"Attestation binding: {att_hash}")

content = json.dumps(aibom, sort_keys=True).encode()
aibom["provenance_hash"] = hashlib.sha256(content).hexdigest()

# Bind the qualification's notarized evidence into the AIBOM when present —
# the AIBOM then points at the evaluation card whose bytes are chained in
# the ledger, closing the loop between "claim" and "recorded evidence".
card_path = EVAL_DIR / "output" / "evaluation-card.json"
receipt_path = EVAL_DIR / "output" / "evalcard-receipt.json"
if card_path.exists():
    eval_card = json.loads(card_path.read_text())
    system = eval_card["systems"][0]
    aibom["model"]["evaluation"]["eval_card"] = {
        "card_sha256": eval_card["card_sha256"],
        "evidence_label": system["evidence_label"],
        "pass_all_k": system["pass_all_k"]["value"],
        "single_attempt_rate": system["single_attempt_rate"]["value"],
        "trials": system["repetition"]["total_trials"],
        "reliability_claimable": system["reliability_claimable"],
    }
    if receipt_path.exists():
        receipt = json.loads(receipt_path.read_text())
        aibom["model"]["evaluation"]["eval_card"]["notarized"] = True
        aibom["model"]["evaluation"]["eval_card"]["ledger_entry_hash"] = receipt["entry_hash"]
        aibom["model"]["evaluation"]["eval_card"]["chain_position"] = receipt["chain_position"]
    if isinstance(eval_results.get("provenance"), dict):
        aibom["model"]["evaluation"]["provenance"] = eval_results["provenance"]
    # The provenance hash covers the card binding, so recompute it.
    content = json.dumps({k: v for k, v in aibom.items() if k != "provenance_hash"},
                         sort_keys=True).encode()
    aibom["provenance_hash"] = hashlib.sha256(content).hexdigest()
    print("Evaluation card bound into AIBOM "
          f"({eval_card['card_sha256'][:16]}...)")

output_path = BASE_DIR / "sovereign-granite-2b.aibom.json"
output_path.write_text(json.dumps(aibom, indent=2) + "\n")
print(f"AIBOM written. Provenance hash: {aibom['provenance_hash']}")

try:
    import httpx
    r = httpx.post(f"{LEDGER_API}/api/entries", json={
        "entry_type": "model.aibom.registered",
        "agent_id": "model-lifecycle/aibom/generate.py",
        "content": json.dumps({
            "model_name": "sovereign-granite-2b-instruct",
            "provenance_hash": aibom["provenance_hash"],
            "all_benchmarks_pass": aibom["model"]["evaluation"]["all_pass"],
        }),
        "content_type": "application/json",
        "source_id": "sovereign-ai-lab",
    }, timeout=5)
    entry = r.json()
    aibom["ledger_entry"] = entry.get("entry_hash")
    output_path.write_text(json.dumps(aibom, indent=2) + "\n")
    print(f"Ledger entry: {entry.get('entry_hash')}")
except Exception as e:
    print(f"Warning: Could not write to ledger: {e}")

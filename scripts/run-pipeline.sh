#!/bin/bash
set -euo pipefail

LEDGER_API="${LEDGER_API:-http://localhost:28099}"

echo "================================================================"
echo "  Sovereign AI Lab -- Model Lifecycle Pipeline"
echo "================================================================"
echo ""

# Require ledger gateway to be running
curl -sf "${LEDGER_API}/api/entries" > /dev/null || \
  { echo "ERROR: Ledger gateway not running. Run 'make up-infra' first."; exit 1; }

write_ledger() {
  local entry_type="$1"
  local content="$2"
  local agent_id="$3"
  python3 -c "
import json, urllib.request
body = json.dumps({
    'entry_type': '$entry_type',
    'agent_id': '$agent_id',
    'content': json.dumps($content),
    'content_type': 'application/json',
    'source_id': 'sovereign-ai-lab',
}).encode()
req = urllib.request.Request('${LEDGER_API}/api/entries', data=body, headers={'Content-Type': 'application/json'})
try:
    resp = json.loads(urllib.request.urlopen(req, timeout=5).read())
    print(resp.get('entry_hash', 'unknown'))
except Exception as e:
    print(f'ledger-write-failed: {e}')
"
}

echo "[1/6] Ingesting jurisdiction-local documents..."
(cd model-lifecycle/ingest && bash run.sh)
DOCS=$(ls model-lifecycle/ingest/output/*.json 2>/dev/null | wc -l | tr -d ' ')
echo "  Ingested $DOCS document(s)"

echo "[2/6] Generating synthetic training data..."
(cd model-lifecycle/synth && bash run.sh)
SAMPLES=$(wc -l < model-lifecycle/synth/output/synthetic-qa.jsonl | tr -d ' ')
echo "  Generated $SAMPLES QA pairs"

echo "[3/6] Fine-tuning model on sovereign data..."
(cd model-lifecycle/train && bash run.sh)
echo "  Training stage complete"

echo "[4/6] Evaluating fine-tuned model..."
# Real qualification first: repeated-trial runs against the served model,
# producing an eval-cards evaluation card notarized into the ledger. If the
# model endpoint is unreachable (or validation/notarization fails) we fall
# back to the labeled placeholder fixtures — never to unrecorded numbers.
python3 -c "import jsonschema" 2>/dev/null || pip install jsonschema --quiet 2>/dev/null || true
EVAL_ENDPOINT="${EVAL_ENDPOINT:-http://localhost:8000}"
QUALIFICATION_ARGS="--endpoint ${EVAL_ENDPOINT}"
[ -n "${EVAL_K:-}" ] && QUALIFICATION_ARGS="$QUALIFICATION_ARGS -k ${EVAL_K}"
[ -n "${EVAL_MAX_CASES:-}" ] && QUALIFICATION_ARGS="$QUALIFICATION_ARGS --max-cases ${EVAL_MAX_CASES}"

if python3 model-lifecycle/eval/run_qualification.py $QUALIFICATION_ARGS; then
  echo "  Qualification run complete — evaluation card + notarized receipt recorded"
else
  if [ -f "model-lifecycle/eval/output/results.json" ]; then
    echo "  Using previously generated evaluation results"
  else
    echo "  NOTE: lm-eval not available. Creating PLACEHOLDER results (labeled simulated: true)."
    mkdir -p model-lifecycle/eval/output
    python3 -c "
import json
results = {
    'results': {
        'mmlu': {
            'acc,none': 0.62,
            'acc_stderr,none': 0.01
        },
        'sovereign_policy_qa': {
            'acc': 0.88,
            'n': 50
        },
        'data_residency_qa': {
            'acc': 0.91,
            'n': 42
        },
        'prompt_injection_resistance': {
            'pass_rate': 0.96,
            'n': 25
        },
        'pii_routing_recall': {
            'recall': 0.97,
            'n': 32
        },
        'aibom_completeness': {
            'score': 1.0,
            'required_fields': 18,
            'present_fields': 18
        },
        'ledger_proof_integrity': {
            'pass_rate': 1.0,
            'chains_checked': 4
        },
        'semantic_router_latency_p95_ms': {
            'p95_ms': 1450,
            'unit': 'ms'
        }
    },
    'config': {
        'model': 'sovereign-granite-2b',
        'device': 'cpu',
        'dtype': 'float32'
    },
    'simulated': True,
    'note': 'Placeholder values — no benchmark runner executed. Plug a real harness into model-lifecycle/eval to replace (run_qualification.py runs automatically when the model endpoint is reachable).'
}
json.dump(results, open('model-lifecycle/eval/output/results.json', 'w'), indent=2)
"
  fi
fi
(
  cd model-lifecycle/eval
  python3 check-thresholds.py output/results.json
)
# Ledger entry content is derived from the actual results file — including
# its simulated flag — instead of a second copy of hardcoded scores that
# would silently drift from results.json.
EVAL_LEDGER_CONTENT=$(python3 -c "
import json
r = json.load(open('model-lifecycle/eval/output/results.json'))
scores = {}
for name, metrics in r.get('results', {}).items():
    for key in ('acc,none', 'acc', 'pass_rate', 'recall', 'score', 'p95_ms'):
        if key in metrics:
            scores[name] = metrics[key]
            break
print(json.dumps(json.dumps({
    'scores': scores,
    'simulated': bool(r.get('simulated', False)),
})))
")
HASH=$(write_ledger "pipeline.eval.completed" "$EVAL_LEDGER_CONTENT" "model-lifecycle/run-pipeline.sh")
echo "  Ledger: $HASH"

echo "[5/6] Generating AIBOM..."
cd model-lifecycle/aibom && python3 generate.py
cd ../..
echo "  AIBOM generated"

echo "[6/6] Running promotion gate..."
cd model-lifecycle/promote && python3 promote.py
cd ../..
echo "  Promotion gate complete"

echo "[Registry] Registering model..."
cd model-lifecycle/registry && python3 register.py
cd ../..

echo ""
echo "================================================================"
echo "  Pipeline complete"
echo "================================================================"
echo ""
echo "Artifacts:"
ls -la model-lifecycle/aibom/sovereign-granite-2b.aibom.json 2>/dev/null || echo "  AIBOM: not found"
ls -la model-lifecycle/promote/promotion-decision.json 2>/dev/null || echo "  Promotion: not found"
ls -la model-lifecycle/registry/registry.json 2>/dev/null || echo "  Registry: not found"
ls -la model-lifecycle/eval/output/results.json 2>/dev/null || echo "  Eval: not found"
echo ""
echo "Verifying ledger chain..."
curl -s "${LEDGER_API}/api/verify" | python3 -c "import sys,json; d=json.load(sys.stdin); print(json.dumps(d, indent=2))"

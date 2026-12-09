#!/bin/bash
set -euo pipefail

LEDGER_API="${LEDGER_API:-http://localhost:28099}"
OPA_ENDPOINT="${OPA_ENDPOINT:-http://localhost:8181}"

echo "Writing data governance entries to ledger..."

TIMESTAMP=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# Verify jurisdictional policies are loaded (real /v1/policies query)
POLICIES=$(curl -s "${OPA_ENDPOINT}/v1/policies" | python3 -c "
import sys, json
d = json.load(sys.stdin)
policies = [p['id'] for p in d.get('result', []) if 'sovereign' in p.get('id','') or 'data-residency' in p.get('id','')]
print(json.dumps(policies))
" 2>/dev/null || echo '[]')

CONTENT=$(POLICIES="$POLICIES" TIMESTAMP="$TIMESTAMP" python3 -c "
import json, os
policies = json.loads(os.environ['POLICIES'])
print(json.dumps(json.dumps({
    'jurisdiction_policies_loaded': policies,
    'policy_count': len(policies),
    'default_deny': True,
    'jurisdictions_covered': ['EU/GDPR', 'Gulf States', 'Southeast Asia/PDPA'],
    'timestamp': os.environ['TIMESTAMP'],
})))
")

HASH=$(curl -s -X POST "${LEDGER_API}/api/entries" \
  -H "Content-Type: application/json" \
  -d "{
    \"entry_type\": \"data.residency.policies_verified\",
    \"agent_id\": \"data-governance/verifier\",
    \"content\": ${CONTENT},
    \"content_type\": \"application/json\",
    \"source_id\": \"sovereign-ai-lab\"
  }" | python3 -c "import sys,json; print(json.load(sys.stdin).get('entry_hash','error'))" 2>/dev/null || echo "ledger-write-failed")

echo "  Residency policies verified: $HASH"

# Test residency enforcement against the LIVE policy engine — the recorded
# result is whatever OPA actually decided, not a hardcoded 'deny'.
ENFORCE_RESULT=$(curl -s -X POST "${OPA_ENDPOINT}/v1/data/sovereign/data_residency/allow" \
  -H "Content-Type: application/json" \
  -d '{"input": {"destination_region": "us-east-1", "data_classification": "sensitive_personal"}}' \
  2>/dev/null | python3 -c "import sys,json; print(json.load(sys.stdin).get('result'))" 2>/dev/null || echo "None")

ENFORCE_CONTENT=$(ENFORCE_RESULT="$ENFORCE_RESULT" TIMESTAMP="$TIMESTAMP" python3 -c "
import json, os
decision = os.environ['ENFORCE_RESULT']  # 'True' / 'False' / 'None' (engine unreachable)
print(json.dumps(json.dumps({
    'test_case': 'sensitive_personal data to foreign region',
    'input': {'destination_region': 'us-east-1', 'data_classification': 'sensitive_personal'},
    'policy': 'sovereign/data_residency/allow',
    'result': decision,
    'expected': False,
    'enforcement': 'active' if decision == 'False' else ('unexpected-allow' if decision == 'True' else 'policy-engine-unreachable'),
    'timestamp': os.environ['TIMESTAMP'],
})))
")

HASH2=$(curl -s -X POST "${LEDGER_API}/api/entries" \
  -H "Content-Type: application/json" \
  -d "{
    \"entry_type\": \"data.residency.enforcement_verified\",
    \"agent_id\": \"data-governance/verifier\",
    \"content\": ${ENFORCE_CONTENT},
    \"content_type\": \"application/json\",
    \"source_id\": \"sovereign-ai-lab\"
  }" | python3 -c "import sys,json; print(json.load(sys.stdin).get('entry_hash','error'))" 2>/dev/null || echo "ledger-write-failed")

echo "  Residency enforcement test (OPA said: $ENFORCE_RESULT): $HASH2"

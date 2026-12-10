#!/bin/bash
set -euo pipefail

LEDGER_API="${LEDGER_API:-http://localhost:28099}"
OPA_ENDPOINT="${OPA_ENDPOINT:-http://localhost:8181}"

echo "Registering governed agents in ledger..."

TIMESTAMP=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# Accumulates the per-agent OPA decisions so the audit entry reflects
# what the policy engine actually decided, not a hardcoded 'compliant'.
AGENT_AUDIT=""

register_agent() {
  local agent_id="$1"
  local agent_type="$2"
  local spiffe_id="$3"
  local capabilities="$4"

  # Evaluate the agent-lifecycle policy for this identity (real OPA call)
  local POLICY_DECISION
  POLICY_DECISION=$(curl -s -X POST "${OPA_ENDPOINT}/v1/data/sovereign/agent_lifecycle/allow" \
    -H "Content-Type: application/json" \
    -d "{\"input\": {\"agent_identity\": \"${spiffe_id}\", \"action\": \"start\"}}" \
    2>/dev/null | python3 -c "import sys,json; print(json.load(sys.stdin).get('result'))" 2>/dev/null || echo "None")

  AGENT_AUDIT="${AGENT_AUDIT}${POLICY_DECISION},"

  local CONTENT=$(AGENT_ID="$agent_id" AGENT_TYPE="$agent_type" SPIFFE_ID="$spiffe_id" \
    CAPABILITIES="$capabilities" POLICY_DECISION="$POLICY_DECISION" TIMESTAMP="$TIMESTAMP" python3 -c "
import json, os
decision = os.environ['POLICY_DECISION']  # 'True' / 'False' / 'None' (engine unreachable)
print(json.dumps(json.dumps({
    'agent_id': os.environ['AGENT_ID'],
    'agent_type': os.environ['AGENT_TYPE'],
    'spiffe_id': os.environ['SPIFFE_ID'],
    'capabilities': json.loads(os.environ['CAPABILITIES']),
    'registered_at': os.environ['TIMESTAMP'],
    'governance': {
        'agent_lifecycle_policy': 'sovereign/agent_lifecycle/allow',
        'policy_decision': decision,
        'policy_bound': decision == 'True',
        'ledger_writer': True,
    },
})))
")

  local HASH=$(curl -s -X POST "${LEDGER_API}/api/entries" \
    -H "Content-Type: application/json" \
    -d "{
      \"entry_type\": \"agent.registered\",
      \"agent_id\": \"agent-control/registrar\",
      \"content\": ${CONTENT},
      \"content_type\": \"application/json\",
      \"source_id\": \"sovereign-ai-lab\",
      \"correlation_id\": \"$spiffe_id\"
    }" | python3 -c "import sys,json; print(json.load(sys.stdin).get('entry_hash','error'))" 2>/dev/null || echo "ledger-write-failed")

  echo "  $agent_id ($agent_type): $HASH [agent_lifecycle policy: $POLICY_DECISION]"
}

register_agent \
  "semantic-router" \
  "classifier" \
  "spiffe://sovereign-ai-lab/agent/semantic-router" \
  '["classify_prompt", "route_inference", "detect_injection", "write_ledger"]'

register_agent \
  "demo-api" \
  "orchestrator" \
  "spiffe://sovereign-ai-lab/agent/demo-api" \
  '["serve_api", "proxy_inference", "evaluate_policy", "read_ledger"]'

register_agent \
  "opa" \
  "policy-engine" \
  "spiffe://sovereign-ai-lab/agent/opa" \
  '["evaluate_policy", "enforce_residency", "gate_promotion"]'

register_agent \
  "ovms-sovereign-granite" \
  "model-server" \
  "spiffe://sovereign-ai-lab/agent/ovms-sovereign-granite" \
  '["serve_inference", "granite-3.2-sovereign"]'

# Agent lifecycle audit — computed from the actual per-agent policy
# decisions above, not self-asserted.
POLICY_CONTENT=$(AGENT_AUDIT="$AGENT_AUDIT" TIMESTAMP="$TIMESTAMP" python3 -c "
import json, os
decisions = [d for d in os.environ['AGENT_AUDIT'].split(',') if d != '']
all_bound = bool(decisions) and all(d == 'True' for d in decisions)
unreachable = any(d == 'None' for d in decisions)
print(json.dumps(json.dumps({
    'total_agents': len(decisions),
    'agent_lifecycle_policy_evaluated': True,
    'all_policy_bound': all_bound,
    'policy_engine_reachable': not unreachable,
    'governance_status': 'compliant' if all_bound and not unreachable else ('degraded' if unreachable else 'non-compliant'),
    'timestamp': os.environ['TIMESTAMP'],
})))
")

HASH=$(curl -s -X POST "${LEDGER_API}/api/entries" \
  -H "Content-Type: application/json" \
  -d "{
    \"entry_type\": \"agent.lifecycle.audit\",
    \"agent_id\": \"agent-control/registrar\",
    \"content\": ${POLICY_CONTENT},
    \"content_type\": \"application/json\",
    \"source_id\": \"sovereign-ai-lab\"
  }" | python3 -c "import sys,json; print(json.load(sys.stdin).get('entry_hash','error'))" 2>/dev/null || echo "ledger-write-failed")

echo "  Agent lifecycle audit: $HASH"

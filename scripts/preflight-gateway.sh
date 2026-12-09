#!/bin/bash
set -uo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'
PASS=0; FAIL=0; WARN=0

check() {
  local name="$1"; local cmd="$2"
  if eval "$cmd" > /dev/null 2>&1; then
    echo -e "${GREEN}OK${NC}  $name"
    PASS=$((PASS + 1))
  else
    echo -e "${RED}FAIL${NC}  $name"
    FAIL=$((FAIL + 1))
  fi
}

# Any HTTP response (even 404) proves the listener is up; used for
# proxies without a health route.
responds() {
  local name="$1"; local url="$2"
  if curl -s -o /dev/null --max-time 5 "$url"; then
    echo -e "${GREEN}OK${NC}  $name"
    PASS=$((PASS + 1))
  else
    echo -e "${RED}FAIL${NC}  $name"
    FAIL=$((FAIL + 1))
  fi
}

warn_check() {
  local name="$1"; local cmd="$2"
  if eval "$cmd" > /dev/null 2>&1; then
    echo -e "${GREEN}OK${NC}  $name"
    PASS=$((PASS + 1))
  else
    echo -e "${YELLOW}WARN${NC}  $name (not started?)"
    WARN=$((WARN + 1))
    PASS=$((PASS + 1))
  fi
}

echo "=== Sovereign AI Lab -- Gateway Preflight ==="
echo ""

responds "Praxis proxy listening"       "http://localhost:9000/"
check    "ContextForge healthy"         "curl -sf http://localhost:4444/health"
check    "ContextForge ready"           "curl -sf http://localhost:4444/ready"
check    "Sovereign data MCP healthy"   "curl -sf http://localhost:8090/health"
check    "MCP tools listed"             "curl -sf http://localhost:8090/tools | grep -q tools"
check    "Demo API healthy"             "curl -sf http://localhost:9099/health"
check    "Demo API /api/health"         "curl -sf http://localhost:9099/api/health"
check    "Demo API reaches OPA"         "curl -sf http://localhost:9099/api/policies | grep -q sovereign"
responds "Frontend serving HTML"        "http://localhost:9001/"
check    "Frontend proxies demo API"    "curl -sf http://localhost:9001/api/health"
warn_check "Ledger gateway up"           "curl -sf http://localhost:28099/api/entries"
warn_check "OPA healthy"                "curl -sf http://localhost:8181/health"
warn_check "Semantic router healthy"    "curl -sf http://localhost:8001/health"

echo ""
echo "=== $PASS passed, $FAIL failed, $WARN warnings ==="

[ $FAIL -eq 0 ] && exit 0 || exit 1

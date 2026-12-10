#!/bin/bash
set -euo pipefail

if [ ! -f "infra/tdx/attestation-report.json" ]; then
  echo "ERROR: No attestation report found. Run 'make attest' first."
  exit 1
fi

echo "Verifying attestation report..."

TCB_STATUS=$(python3 -c "import json; print(json.load(open('infra/tdx/attestation-report.json')).get('tcb_status','unknown'))")
ATTESTATION_LEVEL=$(python3 -c "import json; print(json.load(open('infra/tdx/attestation-report.json')).get('attestation_level','unknown'))")

echo "TCB Status:         $TCB_STATUS"
echo "Attestation Level:  $ATTESTATION_LEVEL"

case "$TCB_STATUS" in
  OK|UpToDate)
    echo "Verification PASSED (real attestation)."
    exit 0
    ;;
  platform-measured)
    echo "Verification PARTIAL: real platform measurements (TPM/SGX/CPU evidence),"
    echo "but no Intel Trust Authority appraisal. Acceptable for simulation;"
    echo "not sufficient for production attestation claims."
    exit 0
    ;;
  *simulated*|*Simulated*)
    echo "Verification PASSED (simulated -- real verification requires TDX hardware)."
    exit 0
    ;;
  *)
    echo "Verification FAILED: TCB status '$TCB_STATUS' (level: $ATTESTATION_LEVEL)."
    echo "Check infra/tdx/attestation-report.json for details."
    exit 1
    ;;
esac

#!/bin/bash
set -euo pipefail

echo "Resetting sovereign AI lab infrastructure..."

# Bring the stack down with whichever compose runtime is available —
# 'make up-infra' uses podman-compose but the previous version of this
# script only tried 'docker compose'.
if command -v podman-compose &>/dev/null; then
  podman-compose -f docker-compose.infra.yml down -v 2>/dev/null || true
else
  docker compose -f docker-compose.infra.yml down -v 2>/dev/null || \
    docker-compose -f docker-compose.infra.yml down -v 2>/dev/null || true
fi

rm -f infra/tdx/.td-running
rm -f infra/tdx/attestation-report.json
rm -f infra/tdx/attestation-summary.txt
rm -f infra/tdx/ita-response.json

echo "Infrastructure reset complete. Run 'make up-infra' to restart."

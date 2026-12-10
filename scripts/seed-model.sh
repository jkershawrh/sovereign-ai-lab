#!/bin/bash
# ── Seed model: download Granite 2B in HF format for local vLLM ──────────
# The local docker-compose.infra.yml stack serves the model with vLLM, which
# loads HF-format weights (safetensors) — it cannot load OpenVINO IR. The
# OpenShift path converts to OpenVINO INT4 in-cluster instead, via
# infrastructure/oberon/convert-sovereign-model.yaml, so this script does not
# need to do the conversion locally.
set -euo pipefail
# Guarded source: 'source <missing>.env 2>/dev/null || true' is a fatal
# error under set -e on some shells (special-builtin failure), so test first.
if [ -f .env ]; then
  source .env
fi

MODEL_ID="ibm-granite/granite-3.2-2b-instruct"
OUTPUT_DIR="inference/models/granite-3.2-2b-instruct"

# ── Idempotency: skip if model already downloaded ─────────────────────────
if [ -f "$OUTPUT_DIR/config.json" ] && [ -f "$OUTPUT_DIR/tokenizer_config.json" ]; then
  echo "HF-format model already present at $OUTPUT_DIR"
  exit 0
fi

echo "Downloading $MODEL_ID from Hugging Face..."
pip install huggingface_hub --quiet

python3 -c "
from huggingface_hub import snapshot_download
snapshot_download(
  repo_id='$MODEL_ID',
  local_dir='$OUTPUT_DIR',
  token='${HF_TOKEN:-}' or None
)
"

echo "Base model ready at $OUTPUT_DIR"
echo "Serving name (vLLM config): granite-3.2-sovereign"

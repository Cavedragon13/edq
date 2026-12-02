#!/bin/bash
# Kandinsky ImageSR 2.0 — image enhance / x2 / x4 upscaler (GGUF Q8_0), Gradio UI
# Port: 8082
set -e
cd /srv/containers/edq
source scripts/dragonsuite_lib.sh

# Honest footprint: measured ~8.5 GB resident on RTX 5070 Ti (2026-12-01, 512px input x1/x2/x4),
# above the model card's 5.92 GiB H100 figure (allocator cache + eager mode).
TOOL_NAME="kandinsky-sr"
REQ_VRAM_MIB=9000
REQ_RAM_MIB=8000
source scripts/vram_guard.sh

SERVICE_NAME="Kandinsky ImageSR"
PORT=8082
VENV="venv_kandinsky_sr"
MODEL_DIR="$DRAGONSUITE_ROOT/models/kandinsky-sr/gguf"

service_header "$SERVICE_NAME" "$PORT"

if [ ! -f "$MODEL_DIR/Kandinsky-ImageSR-2.0-x1-Q8_0.gguf" ] || [ ! -f "$MODEL_DIR/vae/diffusion_pytorch_model.safetensors" ]; then
    echo "❌ Model not found — run: bash scripts/download_kandinsky_sr_models.sh"
    exit 1
fi

vram_preflight || exit 1
clear_port "$PORT"
activate_venv "$VENV"
set_pytorch_env
export HF_HUB_OFFLINE=1

echo "🚀 Starting $SERVICE_NAME..."
setsid nohup python scripts/kandinsky_sr_server.py > /tmp/kandinsky_sr.log 2>&1 &
register_tool $!
echo "⏳ Waiting for service (model load)..."
if wait_for_port "$PORT" 180; then
    echo "✅ $SERVICE_NAME ready at http://192.168.7.226:$PORT"
else
    echo "❌ Not up in time — check /tmp/kandinsky_sr.log"
    tail -15 /tmp/kandinsky_sr.log
    exit 1
fi

#!/bin/bash
# MiniMax H3 Image — standalone web UI over a headless ComfyUI (NVFP4 stack)
# Port: 8088 (UI). ComfyUI (8188) is started alongside if it is not already up.
# Models (already installed under projects/ComfyUI/models/):
#   diffusion_models/MiniMax-H3-Image-ComfyUI-NVFP4.safetensors  (12.5 GB)
#   text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors   (15.7 GB)
#   vae/minimax_h3_image_vae_fp16.safetensors                    (1.2 GB)
set -e
cd /srv/containers/edq
source scripts/dragonsuite_lib.sh

# Honest footprint. Measured 2026-12-03: whole-GPU peak 15.6 GB at 2048x2048 and 4096x4096,
# of which ~0.95 GB is the desktop, so this service needs ~14.6 GB of its own.
# System RAM dipped by ~9-10 GB while generating. Gate unloads ComfyUI's cache if needed.
TOOL_NAME="minimax-h3-image"
REQ_VRAM_MIB=14700
REQ_RAM_MIB=10000
source scripts/vram_guard.sh

SERVICE_NAME="MiniMax H3 Image"
PORT=8088
VENV="venv_minimax_h3_image"
SCRIPT="scripts/h3_image_server.py"
COMFY_MODELS="$DRAGONSUITE_ROOT/projects/ComfyUI/models"

service_header "$SERVICE_NAME" "$PORT"

# Fail fast on missing models (cheaper than failing mid-generation)
for f in "diffusion_models/MiniMax-H3-Image-ComfyUI-NVFP4.safetensors" \
         "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors" \
         "vae/minimax_h3_image_vae_fp16.safetensors"; do
    if [ ! -f "$COMFY_MODELS/$f" ]; then
        echo "❌ Missing model: $COMFY_MODELS/$f"
        echo "   bash scripts/download_minimax_h3_image_models.sh"
        exit 1
    fi
done

vram_preflight || exit 1   # refuses if short; CLEAR=1 bash scripts/start_minimax_h3_image.sh makes room

# Headless ComfyUI does the generating; start it only if it is not already answering.
if ! curl -s --max-time 3 http://127.0.0.1:8188/system_stats > /dev/null; then
    echo "🔌 ComfyUI not running — starting it..."
    bash scripts/start_comfyui.sh
fi

clear_port "$PORT"
activate_venv "$VENV"

echo "🚀 Starting $SERVICE_NAME..."
if pgrep -f "[h]3_image_server.py" > /dev/null; then
    echo "✓ Already running on port $PORT"
else
    mkdir -p /home/edq/ai_generated/minimax-h3-image
    nohup python "$SCRIPT" > /tmp/minimax_h3_image.log 2>&1 &
    register_tool $!
    echo "⏳ Waiting for service..."
    if wait_for_port "$PORT" 60; then
        echo "✅ $SERVICE_NAME ready at http://192.168.7.226:$PORT"
    else
        echo "❌ Not up in time — check /tmp/minimax_h3_image.log"
        tail -15 /tmp/minimax_h3_image.log
        exit 1
    fi
fi

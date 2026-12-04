#!/bin/bash
# VTracer — raster image -> SVG tracer (visioncortex vtracer 1.0.0, CPU only) with web UI
# Port: 8042. No model weights, so there is no download script.
set -e
cd /srv/containers/edq
source scripts/dragonsuite_lib.sh

# CPU only: zero VRAM, modest RAM (a 3000 px trace used well under 1 GB; large inputs are capped).
TOOL_NAME="vtracer"
REQ_VRAM_MIB=0
REQ_RAM_MIB=1500
source scripts/vram_guard.sh

SERVICE_NAME="VTracer"
PORT=8042
VENV="venv_vtracer"
SCRIPT="scripts/vtracer_server.py"

service_header "$SERVICE_NAME" "$PORT"

vram_preflight || exit 1
clear_port "$PORT"
activate_venv "$VENV"

echo "🚀 Starting $SERVICE_NAME..."
if pgrep -f "[v]tracer_server.py" > /dev/null; then
    echo "✓ Already running on port $PORT"
else
    mkdir -p /home/edq/ai_generated/vtracer
    nohup python "$SCRIPT" > /tmp/vtracer.log 2>&1 &
    register_tool $!
    echo "⏳ Waiting for service..."
    if wait_for_port "$PORT" 30; then
        echo "✅ $SERVICE_NAME ready at http://192.168.7.226:$PORT"
    else
        echo "❌ Not up in time — check /tmp/vtracer.log"
        tail -15 /tmp/vtracer.log
        exit 1
    fi
fi

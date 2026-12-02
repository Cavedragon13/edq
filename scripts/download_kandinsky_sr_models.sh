#!/bin/bash
# Pre-download Kandinsky ImageSR 2.0 (GGUF Q8_0) — run once before first launch.
# Source: https://huggingface.co/kandinskylab/Kandinsky-ImageSR-2.0-GGUF (MIT, not gated)
# Size: ~4.4 GB (4.24 GB transformer GGUF + 168 MB VAE + small configs)
set -e
cd /srv/containers/edq
source venv_kandinsky_sr/bin/activate

python3 << 'PYEOF'
import os
from huggingface_hub import snapshot_download

repo_id = "kandinskylab/Kandinsky-ImageSR-2.0-GGUF"
local_dir = "/srv/containers/edq/models/kandinsky-sr/gguf"
os.makedirs(local_dir, exist_ok=True)
print(f"Downloading {repo_id} -> {local_dir}")
snapshot_download(
    repo_id=repo_id,
    local_dir=local_dir,
    ignore_patterns=["python/*", "examples/*", "README.md", ".gitattributes"],
)
print("done")
PYEOF
echo "All models ready. Launch with: bash scripts/start_kandinsky_sr.sh"

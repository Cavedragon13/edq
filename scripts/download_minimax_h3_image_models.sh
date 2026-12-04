#!/bin/bash
# Pre-download the MiniMax H3 Image NVFP4 stack (~30 GB) into ComfyUI's model folders.
# Run once before first launch. Safe to re-run (hf skips complete files).
# Pruned-model NVFP4 build: fits a 16 GB RTX 5070 Ti; the original 66 GB BF16 does not.
set -e
cd /srv/containers/edq
HF="/srv/containers/edq/venv_comfyui/bin/hf"
M="/srv/containers/edq/projects/ComfyUI/models"

"$HF" download BennyDaBall/MiniMax-H3-Image-ComfyUI-NVFP4 \
    diffusion_models/MiniMax-H3-Image-ComfyUI-NVFP4.safetensors --local-dir "$M"
"$HF" download Comfy-Org/MiniMax-H3-Image \
    text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors \
    vae/minimax_h3_image_vae_fp16.safetensors --local-dir "$M"

echo "Expected sha256 of the diffusion model: c4580a9c095bd6d133f2d7f78f247bbd0f075d9a44c53de30fd8ecd1c7afc6a1"
sha256sum "$M/diffusion_models/MiniMax-H3-Image-ComfyUI-NVFP4.safetensors"
echo "Models ready. Launch with: bash scripts/start_minimax_h3_image.sh"

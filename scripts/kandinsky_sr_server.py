#!/usr/bin/env python3
"""Kandinsky ImageSR 2.0 (GGUF Q8_0) — enhance / x2 / x4 upscaler. Gradio UI, port 8082."""

from __future__ import annotations

import gpu_runtime  # FIRST — configures the CUDA allocator before torch loads

import time
from datetime import datetime
from pathlib import Path

import gradio as gr
import torch
from PIL import Image

from kandinsky_image_sr.quantization import load_quantized_pipeline

PORT = 8082
MODEL_DIR = Path("/srv/containers/edq/models/kandinsky-sr/gguf")
GGUF_FILE = MODEL_DIR / "Kandinsky-ImageSR-2.0-x1-Q8_0.gguf"
OUT_DIR = Path.home() / "ai_generated" / "kandinsky-sr"
MAX_OUTPUT_MP = 100  # refuse requests whose output would exceed this many megapixels

OUT_DIR.mkdir(parents=True, exist_ok=True)

print("Loading Kandinsky ImageSR (GGUF Q8_0)...", flush=True)
pipe = load_quantized_pipeline(str(MODEL_DIR), GGUF_FILE, "cuda")
print("Model loaded.", flush=True)

SCALE_CHOICES = [("Enhance only (×1)", 1), ("Upscale ×2", 2), ("Upscale ×4", 4)]


def run(image: Image.Image | None, scale: int, creativity: int):
    if image is None:
        raise gr.Error("Drop an image first.")
    scale, creativity = int(scale), int(creativity)
    w, h = image.size
    out_mp = (w * scale) * (h * scale) / 1e6
    if out_mp > MAX_OUTPUT_MP:
        raise gr.Error(f"Output would be {out_mp:.0f} MP (limit {MAX_OUTPUT_MP} MP). Use a smaller input or scale.")
    start = time.time()
    try:
        with gpu_runtime.oom_guard("super-resolution"):
            result = pipe(image, upscale_factor=scale, creativity=creativity).images[0]
    except RuntimeError as e:
        raise gr.Error(str(e))
    elapsed = time.time() - start

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = OUT_DIR / f"kandinsky-sr_x{scale}_c{creativity}_{stamp}.png"
    result.save(path, compress_level=1)
    result.save(OUT_DIR / "latest.png", compress_level=1)
    info = f"{w}×{h} → {result.width}×{result.height} in {elapsed:.1f}s · saved {path.name}"
    return result, str(path), info


DARK_JS = "() => { document.body.classList.add('dark'); }"

with gr.Blocks(title="Kandinsky ImageSR") as demo:
    gr.Markdown("## Kandinsky ImageSR 2.0 — enhance / upscale (GGUF Q8_0)")
    with gr.Row():
        with gr.Column():
            inp = gr.Image(type="pil", label="Input", image_mode="RGB")
            scale = gr.Radio(SCALE_CHOICES, value=2, label="Mode")
            creativity = gr.Slider(0, 8, value=4, step=1, label="Creativity (0 = faithful, 8 = more invented detail)")
            go = gr.Button("Run", variant="primary")
        with gr.Column():
            out = gr.Image(label="Result", type="pil", format="png")
            file_out = gr.File(label="Saved file")
            status = gr.Textbox(label="Status", interactive=False)
    go.click(run, [inp, scale, creativity], [out, file_out, status], concurrency_limit=1)

if __name__ == "__main__":
    demo.queue().launch(
        server_name="0.0.0.0", server_port=PORT, allowed_paths=[str(OUT_DIR)],
        theme=gr.themes.Base(), js=DARK_JS,
    )

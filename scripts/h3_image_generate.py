#!/usr/bin/env python3
"""MiniMax-H3-Image text-to-image via a headless local ComfyUI (port 8188).

Standard library only. Builds the same graph as the official Comfy-Org template
with the prompt expander OFF (UNETLoader -> KSampler <- MiniMaxH3ImageConditioning,
CLIPLoader type "minimax", VAELoader, ConditioningZeroOut as negative).
Fixed by the distilled model: 6 steps, CFG 1, euler / simple.

Usage:
  h3_image_generate.py "a long, detailed English paragraph" --size 2048x2048 --seed 1
Writes PNG(s) to /home/edq/ai_generated/minimax-h3-image/ unless --out is given.
Needs ComfyUI running: scripts/start_comfyui.sh
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HOST = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188")
UNET = "MiniMax-H3-Image-ComfyUI-NVFP4.safetensors"
CLIP = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
VAE = "minimax_h3_image_vae_fp16.safetensors"
DEFAULT_OUT = "/home/edq/ai_generated/minimax-h3-image"


def build_graph(prompt: str, width: int, height: int, seed: int, prefix: str,
                preview: bool = False) -> dict:
    """preview=True ends in PreviewImage (temp file, no copy in ComfyUI/output); the
    web UI uses it and saves its own timestamped copy into ai_generated/."""
    out_node = ({"class_type": "PreviewImage", "inputs": {"images": ["8", 0]}} if preview else
                {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": prefix}})
    return {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": UNET, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": CLIP, "type": "minimax", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "5": {"class_type": "MiniMaxH3ImageConditioning",
              "inputs": {"clip": ["2", 0], "vae": ["3", 0], "prompt": prompt,
                         "width": width, "height": height}},
        "6": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["5", 0]}},
        "7": {"class_type": "KSampler",
              "inputs": {"model": ["1", 0], "positive": ["5", 0], "negative": ["6", 0],
                         "latent_image": ["5", 1], "seed": seed, "steps": 6, "cfg": 1,
                         "sampler_name": "euler", "scheduler": "simple", "denoise": 1}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": out_node,
    }


def http_json(path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(HOST + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"ComfyUI HTTP {e.code}: {e.read().decode(errors='replace')[:2000]}")
    except urllib.error.URLError as e:
        sys.exit(f"Cannot reach ComfyUI at {HOST} ({e.reason}). Start it: scripts/start_comfyui.sh")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("prompt", help="detailed English description, or @file.txt to read from a file")
    ap.add_argument("--size", default="2048x2048", help="WIDTHxHEIGHT, multiples of 32 (4 MP floor, 16 MP best)")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--timeout", type=int, default=1800)
    args = ap.parse_args()

    prompt = open(args.prompt[1:]).read().strip() if args.prompt.startswith("@") else args.prompt
    width, height = (int(x) for x in args.size.lower().split("x"))
    if width % 32 or height % 32:
        sys.exit("width and height must be multiples of 32")
    seed = args.seed if args.seed is not None else int(time.time()) % (2**31)

    prefix = f"h3image/{time.strftime('%Y%m%d_%H%M%S')}_s{seed}"
    t0 = time.time()
    pid = http_json("/prompt", {"prompt": build_graph(prompt, width, height, seed, prefix)})["prompt_id"]
    print(f"queued {pid} ({width}x{height}, seed {seed})", flush=True)

    while True:
        hist = http_json(f"/history/{pid}")
        if pid in hist:
            entry = hist[pid]
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                msgs = [m for m in status.get("messages", []) if m[0] == "execution_error"]
                sys.exit(f"generation failed: {json.dumps(msgs, indent=1)[:2500]}")
            break
        if time.time() - t0 > args.timeout:
            sys.exit("timed out waiting for ComfyUI")
        time.sleep(2)

    os.makedirs(args.out, exist_ok=True)
    saved = []
    for out in entry["outputs"].values():
        for img in out.get("images", []):
            q = urllib.parse.urlencode({"filename": img["filename"], "subfolder": img["subfolder"], "type": img["type"]})
            with urllib.request.urlopen(f"{HOST}/view?{q}", timeout=120) as r:
                dest = os.path.join(args.out, os.path.basename(img["filename"]))
                with open(dest, "wb") as f:
                    f.write(r.read())
            saved.append(dest)
    print(f"done in {time.time() - t0:.1f}s")
    for p in saved:
        print(p)


if __name__ == "__main__":
    main()

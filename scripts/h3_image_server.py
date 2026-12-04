#!/usr/bin/env python3
"""MiniMax H3 Image — standalone web UI (port 8088) over a headless ComfyUI (port 8188).

Serves one dark-mode page plus a small JSON API. Generation goes to ComfyUI using the
same graph as scripts/h3_image_generate.py (imported, single source of truth). Finished
images are copied to /home/edq/ai_generated/minimax-h3-image/ with timestamped names,
a .json sidecar (prompt/seed/size) and a cached thumbnail.

Only dependency beyond the stdlib: Pillow (venv_minimax_h3_image) for thumbnails.
On SIGTERM it asks ComfyUI to unload its cached models, so stopping this service
frees VRAM while ComfyUI itself stays up for other users (MCP servers).
"""
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from h3_image_generate import build_graph  # noqa: E402

try:
    from PIL import Image
except ImportError:  # thumbnails degrade to full-size images
    Image = None

PORT = int(os.environ.get("H3_UI_PORT", "8088"))
COMFY = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188")
GALLERY = Path(os.environ.get("H3_GALLERY", "/home/edq/ai_generated/minimax-h3-image"))
THUMBS = GALLERY / ".thumbs"
HTML = Path(__file__).resolve().parent / "h3_image_ui.html"
MAX_AREA = 21_000_000       # model working range is about 4-20 MP
MIN_AREA = 1_000_000
NAME_RE = re.compile(r"^h3image_\d{8}_\d{6}_s\d+\.png$")
JOB_RE = re.compile(r"^[0-9a-f-]{36}$")

GALLERY.mkdir(parents=True, exist_ok=True)
THUMBS.mkdir(parents=True, exist_ok=True)
JOBS: dict[str, dict] = {}          # prompt_id -> {prompt,width,height,seed,t0}
JOBS_LOCK = threading.Lock()


def comfy(path: str, payload: dict | None = None, timeout: int = 30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(COMFY + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def comfy_up() -> bool:
    try:
        comfy("/system_stats", timeout=3)
        return True
    except Exception:
        return False


def sidecar(name: str) -> Path:
    return GALLERY / (name[:-4] + ".json")


def make_thumb(name: str) -> str:
    """Return the URL path of a thumbnail for gallery image `name` (creating it)."""
    src, dst = GALLERY / name, THUMBS / (name[:-4] + ".webp")
    if Image is None:
        return f"/img/{name}"
    if not dst.exists():
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((640, 640))
            im.save(dst, "WEBP", quality=82)
    return f"/thumb/{dst.name}"


def entry(name: str) -> dict:
    meta = {}
    sc = sidecar(name)
    if sc.exists():
        try:
            meta = json.loads(sc.read_text())
        except ValueError:
            pass
    return {"name": name, "url": f"/img/{name}", "thumb": make_thumb(name), **meta}


def list_gallery(limit: int = 200) -> list[dict]:
    files = sorted((p for p in GALLERY.glob("h3image_*.png") if NAME_RE.match(p.name)),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    return [entry(p.name) for p in files]


def validate(body: dict) -> tuple[str, int, int, int]:
    prompt = str(body.get("prompt", "")).strip()
    if not prompt:
        raise ValueError("Prompt is empty.")
    if len(prompt) > 20000:
        raise ValueError("Prompt is too long (max 20000 characters).")
    width, height = int(body.get("width", 0)), int(body.get("height", 0))
    if width % 32 or height % 32 or width < 256 or height < 256:
        raise ValueError("Width and height must be multiples of 32 (at least 256).")
    if not MIN_AREA <= width * height <= MAX_AREA:
        raise ValueError(f"Size {width}x{height} is outside the model's range (about 1-21 megapixels).")
    seed = body.get("seed")
    seed = int(seed) if seed not in (None, "") else int(time.time() * 1000) % (2**31)
    if not 0 <= seed < 2**63:
        raise ValueError("Seed out of range.")
    return prompt, width, height, seed


def start_job(body: dict) -> dict:
    prompt, width, height, seed = validate(body)
    graph = build_graph(prompt, width, height, seed, "unused", preview=True)
    try:
        pid = comfy("/prompt", {"prompt": graph})["prompt_id"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ComfyUI rejected the job: {e.read().decode(errors='replace')[:600]}")
    except urllib.error.URLError:
        raise RuntimeError("ComfyUI is not reachable on port 8188. Relaunch this service from the dashboard.")
    with JOBS_LOCK:
        JOBS[pid] = {"prompt": prompt, "width": width, "height": height, "seed": seed, "t0": time.time()}
    return {"id": pid, "seed": seed}


def job_status(pid: str) -> dict:
    with JOBS_LOCK:
        job = JOBS.get(pid)
    if job is None:
        return {"status": "unknown", "error": "Job not known to this server (restarted?)."}
    elapsed = round(time.time() - job["t0"], 1)
    try:
        hist = comfy(f"/history/{pid}")
    except Exception as e:
        return {"status": "error", "error": f"ComfyUI unreachable: {e}", "elapsed": elapsed}
    if pid not in hist:
        try:
            q = comfy("/queue")
            running = any(item[1] == pid for item in q.get("queue_running", []))
            pos = next((i for i, item in enumerate(q.get("queue_pending", [])) if item[1] == pid), None)
        except Exception:
            running, pos = False, None
        return {"status": "running" if running else "queued", "queue_position": pos, "elapsed": elapsed}
    h = hist[pid]
    st = h.get("status", {})
    if st.get("status_str") == "error":
        msg = "Generation failed."
        for m in st.get("messages", []):
            if m[0] == "execution_error":
                msg = f"{m[1].get('exception_type', 'Error')}: {str(m[1].get('exception_message', '')).strip()[:500]}"
        if "out of memory" in msg.lower():
            msg += " — try a smaller size, or close other GPU programs."
        return {"status": "error", "error": msg, "elapsed": elapsed}
    name = f"h3image_{time.strftime('%Y%m%d_%H%M%S', time.localtime(job['t0']))}_s{job['seed']}.png"
    if not (GALLERY / name).exists():
        img = next((i for o in h.get("outputs", {}).values() for i in o.get("images", [])), None)
        if img is None:
            return {"status": "error", "error": "ComfyUI finished but returned no image.", "elapsed": elapsed}
        q = urllib.parse.urlencode({"filename": img["filename"], "subfolder": img["subfolder"], "type": img["type"]})
        with urllib.request.urlopen(f"{COMFY}/view?{q}", timeout=120) as r:
            data = r.read()
        tmp = GALLERY / (name + ".part")
        tmp.write_bytes(data)
        tmp.rename(GALLERY / name)
        meta = {"prompt": job["prompt"], "seed": job["seed"], "width": job["width"], "height": job["height"],
                "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(job["t0"])),
                "seconds": elapsed}
        sidecar(name).write_text(json.dumps(meta, indent=1))
        (GALLERY / "latest.json").write_text(json.dumps({"file": name, **meta}, indent=1))
    return {"status": "done", "image": entry(name), "elapsed": elapsed}


def free_vram() -> bool:
    try:
        comfy("/free", {"unload_models": True, "free_memory": True}, timeout=10)
        return True
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "H3ImageUI/1.0"

    def log_message(self, fmt, *args):  # keep the service log readable
        if "/api/job" not in (args[0] if args else ""):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, code: int, obj):
        self.send(code, json.dumps(obj).encode(), "application/json", {"Cache-Control": "no-store"})

    def file(self, path: Path, ctype: str):
        if not path.is_file():
            return self.json(404, {"error": "not found"})
        self.send(200, path.read_bytes(), ctype, {"Cache-Control": "public, max-age=86400"})

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            # Embed the gallery so the page paints with thumbnails (no empty flash). "</" is
            # escaped so prompt text can never close the script tag.
            blob = json.dumps(list_gallery()).replace("</", "<\\/")
            page = HTML.read_text().replace("<!--GALLERY-->", f"<script>window.__GALLERY__={blob};</script>", 1)
            return self.send(200, page.encode(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
        if p == "/api/status":
            up = comfy_up()
            info = {"comfyui": up, "gallery": str(GALLERY)}
            if up:
                try:
                    q = comfy("/queue", timeout=3)
                    info["running"], info["pending"] = len(q["queue_running"]), len(q["queue_pending"])
                    d = comfy("/system_stats", timeout=3)["devices"][0]
                    info["vram_used_gb"] = round((d["vram_total"] - d["vram_free"]) / 1e9, 1)
                    info["vram_total_gb"] = round(d["vram_total"] / 1e9, 1)
                except Exception:
                    pass
            return self.json(200, info)
        if p == "/api/gallery":
            return self.json(200, list_gallery())
        if p.startswith("/api/job/"):
            pid = p.rsplit("/", 1)[1]
            if not JOB_RE.match(pid):
                return self.json(400, {"error": "bad job id"})
            return self.json(200, job_status(pid))
        if p.startswith("/img/"):
            name = urllib.parse.unquote(p[5:])
            return self.file(GALLERY / name, "image/png") if NAME_RE.match(name) else self.json(404, {"error": "not found"})
        if p.startswith("/thumb/"):
            name = urllib.parse.unquote(p[7:])
            ok = re.match(r"^h3image_\d{8}_\d{6}_s\d+\.webp$", name)
            return self.file(THUMBS / name, "image/webp") if ok else self.json(404, {"error": "not found"})
        return self.json(404, {"error": "not found"})

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(min(length, 200_000)) or b"{}")
        except ValueError:
            return self.json(400, {"error": "bad JSON"})
        try:
            if p == "/api/generate":
                return self.json(200, start_job(body))
            if p == "/api/free":
                return self.json(200, {"freed": free_vram()})
        except ValueError as e:
            return self.json(400, {"error": str(e)})
        except RuntimeError as e:
            return self.json(502, {"error": str(e)})
        return self.json(404, {"error": "not found"})


def main():
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)

    def on_term(signum, frame):
        free_vram()  # drop ComfyUI's cached models so stopping this service frees VRAM
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    print(f"MiniMax H3 Image UI on http://0.0.0.0:{PORT}  (ComfyUI {COMFY}, gallery {GALLERY})", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()

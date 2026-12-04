#!/usr/bin/env python3
"""VTracer — raster image -> SVG tracer with a web UI (port 8042). CPU only, no model.

Uses visioncortex VTracer 1.0.0 (Python bindings, verified against vtracer/__init__.pyi):
vtracer.Config(...).convert_pixels(rgba_bytes, width, height) -> str. Real RGBA goes in, so a
transparent PNG stays transparent (fully transparent pixels produce no paths).

Outputs: /home/edq/ai_generated/vtracer/vtracer_YYYYMMDD_HHMMSS.svg (+ _source.png, .json
sidecar, latest.svg/latest.json). Stdlib HTTP server + Pillow + vtracer.
"""
import base64
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import vtracer
from PIL import Image, ImageOps

PORT = int(os.environ.get("VTRACER_PORT", "8042"))
GALLERY = Path(os.environ.get("VTRACER_GALLERY", "/home/edq/ai_generated/vtracer"))
HTML = Path(__file__).resolve().parent / "vtracer_ui.html"
MAX_UPLOAD = 60_000_000
NAME_RE = re.compile(r"^vtracer_\d{8}_\d{6}(_\d+)?(_source)?\.(svg|png)$")
PRESETS = {"logo": vtracer.Config, "poster": vtracer.Config.poster,
           "photo": vtracer.Config.photo, "bw": vtracer.Config.bw}
MODES = ("spline", "polygon", "pixel")
GALLERY.mkdir(parents=True, exist_ok=True)
LOCK = threading.Lock()  # one trace at a time; they are CPU heavy


def opt_num(body: dict, key: str, kind, lo, hi):
    """Optional numeric override: None/'' means 'use the preset default'."""
    v = body.get(key)
    if v in (None, ""):
        return None
    v = kind(v)
    if not lo <= v <= hi:
        raise ValueError(f"{key} must be between {lo} and {hi}.")
    return v


def build_config(body: dict):
    preset = body.get("preset", "logo")
    if preset not in PRESETS:
        raise ValueError("Unknown preset.")
    cfg = PRESETS[preset]()
    mode = body.get("mode") or None
    if mode is not None:
        if mode not in MODES:
            raise ValueError("Unknown mode.")
        cfg.mode = mode
    for key, kind, lo, hi in (("color_precision", int, 1, 8), ("filter_speckle", int, 0, 128),
                              ("corner_threshold", int, 0, 180), ("max_colors", int, 2, 256),
                              ("simplify", float, 0.0, 10.0)):
        v = opt_num(body, key, kind, lo, hi)
        if v is not None:
            setattr(cfg, key, v)
    return preset, cfg


def trace(raw: bytes, body: dict) -> dict:
    preset, cfg = build_config(body)
    max_side = opt_num(body, "max_side", int, 500, 6000) or 3000
    hard_alpha = bool(body.get("hard_alpha", True))
    with Image.open(BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGBA")
    src_size = im.size
    if max(im.size) > max_side:  # speed/size cap; downscale only
        s = max_side / max(im.size)
        im = im.resize((max(1, round(im.width * s)), max(1, round(im.height * s))), Image.Resampling.LANCZOS)
    if hard_alpha:  # kills the dark fringe from semi-transparent edge pixels
        a = im.getchannel("A").point(lambda v: 255 if v >= 128 else 0)
        im.putalpha(a)
    has_alpha = im.getchannel("A").getextrema()[0] < 255
    t0 = time.time()
    with LOCK:
        svg = cfg.convert_pixels(im.tobytes(), im.width, im.height)
    secs = round(time.time() - t0, 2)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base, n = f"vtracer_{stamp}", 1
    while (GALLERY / f"{base}.svg").exists():  # two traces in one second
        n += 1
        base = f"vtracer_{stamp}_{n}"
    (GALLERY / f"{base}.svg").write_text(svg, encoding="utf-8")
    im.save(GALLERY / f"{base}_source.png")
    meta = {"file": f"{base}.svg", "source": f"{base}_source.png", "source_name": str(body.get("filename", ""))[:120],
            "source_size": list(src_size), "traced_size": list(im.size), "preset": preset,
            "mode": cfg.mode, "transparent": has_alpha, "paths": svg.count("<path"),
            "svg_bytes": len(svg.encode()), "seconds": secs,
            "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    (GALLERY / f"{base}.json").write_text(json.dumps(meta, indent=1))
    (GALLERY / "latest.json").write_text(json.dumps(meta, indent=1))
    (GALLERY / "latest.svg").write_text(svg, encoding="utf-8")
    return meta


def list_gallery(limit: int = 200) -> list[dict]:
    out = []
    for p in sorted(GALLERY.glob("vtracer_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        try:
            out.append(json.loads(p.read_text()))
        except ValueError:
            pass
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "VTracerUI/1.0"

    def log_message(self, fmt, *args):
        if "/api/status" not in (args[0] if args else ""):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def send(self, code, body: bytes, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, code, obj):
        self.send(code, json.dumps(obj).encode(), "application/json", {"Cache-Control": "no-store"})

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            blob = json.dumps(list_gallery()).replace("</", "<\\/")
            page = HTML.read_text().replace("<!--GALLERY-->", f"<script>window.__GALLERY__={blob};</script>", 1)
            return self.send(200, page.encode(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
        if p == "/api/status":
            return self.json(200, {"ok": True, "vtracer": vtracer.__version__ if hasattr(vtracer, "__version__") else "1.0.0",
                                   "busy": LOCK.locked(), "gallery": str(GALLERY)})
        if p == "/api/gallery":
            return self.json(200, list_gallery())
        if p.startswith("/file/"):
            name = urllib.parse.unquote(p[6:])
            f = GALLERY / name
            if not NAME_RE.match(name) or not f.is_file():
                return self.json(404, {"error": "not found"})
            ctype = "image/svg+xml" if name.endswith(".svg") else "image/png"
            return self.send(200, f.read_bytes(), ctype, {
                "Cache-Control": "public, max-age=3600",
                "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"})
        return self.json(404, {"error": "not found"})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/convert":
            return self.json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_UPLOAD * 2:
                return self.json(413, {"error": "Upload too large (max ~60 MB)."})
            body = json.loads(self.rfile.read(length) or b"{}")
            raw = base64.b64decode(body["image_b64"])
            if len(raw) > MAX_UPLOAD:
                return self.json(413, {"error": "Image too large (max ~60 MB)."})
            Image.open(BytesIO(raw)).verify()
        except (ValueError, KeyError, TypeError, OSError):
            return self.json(400, {"error": "Send JSON {image_b64, preset?, ...} with a valid PNG/JPEG/WebP image."})
        try:
            return self.json(200, trace(raw, body))
        except ValueError as e:
            return self.json(400, {"error": str(e)})
        except MemoryError:
            return self.json(507, {"error": "Out of memory: lower 'Max side' and try again."})
        except Exception as e:  # noqa: BLE001 - report to UI, keep serving
            return self.json(500, {"error": f"{type(e).__name__}: {e}"})


def main():
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    signal.signal(signal.SIGTERM, lambda s, f: threading.Thread(target=httpd.shutdown, daemon=True).start())
    signal.signal(signal.SIGINT, lambda s, f: threading.Thread(target=httpd.shutdown, daemon=True).start())
    print(f"VTracer UI on http://0.0.0.0:{PORT}  (gallery {GALLERY})", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()

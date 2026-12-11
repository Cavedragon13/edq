#!/usr/bin/env python3
"""Downloads gallery — lightbox + slideshow + video support, port 8060."""

from __future__ import annotations

import hashlib
import time
import os
import json
import mimetypes
import subprocess
import threading
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from PIL import Image

DOWNLOADS = Path.home() / "Downloads"
AI_GENERATED = Path.home() / "ai_generated"
THUMB_CACHE = Path("/tmp/dl_thumbs")
FAVORITES_FILE = Path.home() / ".dl_gallery_favorites.json"
EXHIBIT_BUILDER = Path(__file__).with_name("dl_gallery_exhibit.html")
THUMB_SIZE = (320, 320)
PORT = 8060
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".tif", ".avif"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v"}
MODEL_EXTS = {".glb", ".gltf", ".obj", ".ply", ".stl"}
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS | MODEL_EXTS
MODEL_CACHE = Path("/tmp/dl_models")
STATIC_DIR = Path(__file__).with_name("static")
FAVORITES_KEY = "__favorites__"

THUMB_CACHE.mkdir(exist_ok=True)
MODEL_CACHE.mkdir(exist_ok=True)

_fav_lock = threading.Lock()


def normalize_root_key(key: str) -> str:
    return key if key else "downloads"


def resolve_root(key: str) -> Path | None:
    """Map an allowlisted root key to a directory.

    'downloads' (or empty) -> ~/Downloads; any other key -> ~/ai_generated/<key>.
    The key must be a single path component (no traversal). We validate the name
    BEFORE resolving, then resolve — output_dir entries are often symlinks into
    project dirs, so resolving first would push the target outside ~/ai_generated.
    """
    if key == FAVORITES_KEY:
        return AI_GENERATED  # sentinel; the favorites page never reads this directory directly
    if not key or key == "downloads":
        return DOWNLOADS
    if "/" in key or key in (".", ".."):
        return None
    p = AI_GENERATED / key
    if not p.is_dir():
        return None
    return p.resolve()


def list_output_roots() -> list[str]:
    """All browsable ai_generated subfolders, for the in-gallery folder switcher."""
    if not AI_GENERATED.is_dir():
        return []
    return sorted(p.name for p in AI_GENERATED.iterdir() if p.is_dir())


def load_favorites() -> set[tuple[str, str]]:
    if not FAVORITES_FILE.exists():
        return set()
    try:
        data = json.loads(FAVORITES_FILE.read_text())
        return {(rk, name) for rk, name in data}
    except Exception:
        return set()


def save_favorites(favs: set[tuple[str, str]]) -> None:
    FAVORITES_FILE.write_text(json.dumps(sorted(favs)))


def toggle_favorite(root_key: str, name: str) -> bool:
    """Flip favorite state for (root_key, name); returns the new state."""
    key = (normalize_root_key(root_key), name)
    with _fav_lock:
        favs = load_favorites()
        if key in favs:
            favs.discard(key)
            state = False
        else:
            favs.add(key)
            state = True
        save_favorites(favs)
    return state


def safe_path(name: str, root: Path) -> Path | None:
    try:
        if Path(name).is_absolute() or '..' in Path(name).parts or '\x00' in name:
            return None
        rr = root.resolve()
        p = (rr / name).resolve()
        p.relative_to(rr)
        return p
    except (ValueError, OSError, RuntimeError):
        return None


OPS_LOG = Path.home() / ".cache" / "dl_gallery_ops.jsonl"


def log_op(op: str, root_key: str, pairs: list) -> None:
    """Append-only trail of renames/moves so any batch can be reversed by hand."""
    try:
        OPS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with OPS_LOG.open("a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "op": op, "root": root_key, "pairs": pairs}) + "\n")
    except OSError:
        pass


def clean_name(n: str) -> str | None:
    n = (n or "").strip()
    if not n or len(n) > 150 or n.startswith(".") or any(c in n for c in "/\\\x00"):
        return None
    return n


def remap_favorites(root_key: str, pairs: list) -> None:
    key = normalize_root_key(root_key)
    with _fav_lock:
        favs = load_favorites()
        changed = False
        for old, new in pairs:
            if (key, old) in favs:
                favs.discard((key, old))
                favs.add((key, new))
                changed = True
        if changed:
            save_favorites(favs)


def all_folders(root: Path, limit: int = 400) -> list[str]:
    """Relative paths of every sub-folder (depth <= 3) for the Move dialog."""
    out = []
    base = root.resolve()
    for dp, dns, _ in os.walk(base):
        depth = len(Path(dp).relative_to(base).parts)
        dns[:] = sorted(d for d in dns if not d.startswith(".") and "XXX_DO_NOT_ENTER" not in d)
        if depth >= 3:
            dns[:] = []
        for d in dns:
            out.append((Path(dp).relative_to(base) / d).as_posix())
            if len(out) >= limit:
                return sorted(out, key=str.casefold)
    return sorted(out, key=str.casefold)


def folder_url(root_key: str, subdir: str = '') -> str:
    return '/?' + urlencode({'root': normalize_root_key(root_key), 'dir': subdir})


def list_folders(root: Path, subdir: str = '') -> list[dict]:
    current = safe_path(subdir, root)
    if current is None or not current.is_dir():
        return []
    folders = []
    for entry in current.iterdir():
        if entry.name.startswith('.'):
            continue
        name = (Path(subdir) / entry.name).as_posix()
        target = safe_path(name, root)
        if target is not None and target.is_dir():
            folders.append({'name': entry.name, 'dir': name})
    return sorted(folders, key=lambda f: f['name'].casefold())


def thumb_path(src: Path) -> Path:
    key = hashlib.md5(f"{src}{src.stat().st_mtime}".encode()).hexdigest()
    return THUMB_CACHE / f"{key}.jpg"


def make_thumb(src: Path) -> Path:
    tp = thumb_path(src)
    if not tp.exists():
        img = Image.open(src).convert("RGB")
        img.thumbnail(THUMB_SIZE, Image.LANCZOS)
        img.save(tp, "JPEG", quality=82)
    return tp


def make_model_thumb(src: Path) -> Path:
    """Generic 3D tile (one per extension): dark square, outlined cube, extension label."""
    ext = src.suffix.lower().lstrip(".")
    tp = THUMB_CACHE / f"model_{ext}.jpg"
    if not tp.exists():
        from PIL import ImageDraw
        im = Image.new("RGB", THUMB_SIZE, (24, 26, 32))
        d = ImageDraw.Draw(im)
        c = (150, 160, 185)
        top = [(160, 80), (230, 118), (160, 156), (90, 118)]
        d.polygon(top, outline=c)
        d.line([(90, 118), (90, 196), (160, 234), (160, 156)], fill=c, width=2)
        d.line([(230, 118), (230, 196), (160, 234)], fill=c, width=2)
        d.text((14, 14), "3D", fill=(200, 205, 220))
        d.text((14, THUMB_SIZE[1] - 24), ext.upper(), fill=(120, 128, 150))
        im.save(tp, "JPEG", quality=85)
    return tp


def model_as_glb(src: Path) -> Path:
    """glb/gltf are served as-is; obj/ply/stl are converted once to a cached glb."""
    if src.suffix.lower() in (".glb", ".gltf"):
        return src
    st = src.stat()
    key = hashlib.md5(f"{src}{st.st_mtime}{st.st_size}".encode()).hexdigest()
    out = MODEL_CACHE / f"{key}.glb"
    if not out.exists():
        import trimesh
        tmp = MODEL_CACHE / f"{key}.part.glb"
        trimesh.load(str(src)).export(str(tmp))
        tmp.rename(out)
    return out


def make_video_thumb(src: Path) -> Path | None:
    tp = thumb_path(src)
    if not tp.exists():
        try:
            result = subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", "1", "-i", str(src),
                    "-vframes", "1",
                    "-vf", "scale=320:320:force_original_aspect_ratio=decrease,pad=320:320:(ow-iw)/2:(oh-ih)/2:black",
                    str(tp),
                ],
                capture_output=True,
                timeout=15,
            )
            if result.returncode != 0 or not tp.exists():
                return None
        except Exception:
            return None
    return tp if tp.exists() else None


_dim_cache: dict[tuple[str, float], tuple[int, int]] = {}


def image_dims(src: Path) -> tuple[int, int]:
    """(width, height) from the image header only; cached by path+mtime. (1, 1) if unreadable."""
    try:
        key = (str(src), src.stat().st_mtime)
        if key not in _dim_cache:
            with Image.open(src) as im:
                _dim_cache[key] = im.size
        return _dim_cache[key]
    except Exception:
        return (1, 1)


def file_meta(src: Path) -> dict:
    """Path, size, dimensions and any embedded text (PNG chunks, EXIF description/comment)."""
    st = src.stat()
    out = {"path": str(src), "bytes": st.st_size, "mtime": st.st_mtime, "width": 0, "height": 0, "text": []}
    if src.suffix.lower() in VIDEO_EXTS | MODEL_EXTS:
        return out
    try:
        with Image.open(src) as im:
            out["width"], out["height"] = im.size
            found = [(str(k), v[:20000]) for k, v in im.info.items() if isinstance(v, str) and v.strip()]
            try:
                ex = im.getexif()
                desc = ex.get(0x010E)
                if isinstance(desc, str) and desc.strip():
                    found.append(("ImageDescription", desc))
                uc = ex.get_ifd(0x8769).get(0x9286)
                if isinstance(uc, bytes):
                    enc = "utf-16" if uc[:7] == b"UNICODE" else "utf-8"
                    txt = uc[8:].decode(enc, "ignore").strip("\x00 ")
                    if txt:
                        found.append(("UserComment", txt))
            except Exception:
                pass
            out["text"] = [list(t) for t in found]
    except Exception:
        pass
    return out


def list_media(root_key: str, root: Path, favs: set[tuple[str, str]], subdir: str = '') -> list[dict]:
    """Media items for a page render. Each item carries its own 'root' so the
    favorites view can aggregate files that live under different roots."""
    if root_key == FAVORITES_KEY:
        items = []
        for rk, name in favs:
            r = resolve_root(rk)
            if r is None:
                continue
            src = safe_path(name, r)
            if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
                continue
            items.append({
                "name": name, "video": src.suffix.lower() in VIDEO_EXTS, "model": src.suffix.lower() in MODEL_EXTS,
                "root": rk, "fav": True, "mtime": src.stat().st_mtime, "size": src.stat().st_size,
                "dims": (1, 1) if src.suffix.lower() in VIDEO_EXTS | MODEL_EXTS else image_dims(src),
            })
        items.sort(key=lambda m: m["mtime"], reverse=True)
        return items

    current = safe_path(subdir, root)
    if current is None or not current.is_dir():
        return []
    files = [f for f in current.iterdir()
             if not f.name.startswith('.') and f.is_file() and f.suffix.lower() in MEDIA_EXTS
             and safe_path((Path(subdir) / f.name).as_posix(), root) is not None]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return [
        {
            "name": (Path(subdir) / f.name).as_posix(), "video": f.suffix.lower() in VIDEO_EXTS, "model": f.suffix.lower() in MODEL_EXTS,
            "root": root_key, "fav": (root_key, (Path(subdir) / f.name).as_posix()) in favs,
            "dims": (1, 1) if f.suffix.lower() in VIDEO_EXTS | MODEL_EXTS else image_dims(f),
            "mtime": f.stat().st_mtime, "size": f.stat().st_size,
        }
        for f in files
    ]


def gallery_html(root_key: str, root: Path, subdir: str = '') -> bytes:
    root_key = normalize_root_key(root_key)
    is_favorites = root_key == FAVORITES_KEY
    is_dl = (not is_favorites) and root == DOWNLOADS
    if is_favorites:
        title = "★ Favorites"
        where = "your favorites"
    else:
        title = f"{Path(subdir).name} — Gallery" if subdir else ("Downloads Gallery" if is_dl else f"{root_key} — Gallery")
        where = ("~/Downloads" if is_dl else f"~/ai_generated/{root_key}") + (f"/{subdir}" if subdir else '')
    title, where = escape(title), escape(where)
    favs = load_favorites()
    media = list_media(root_key, root, favs, subdir)
    media_json = json.dumps(media).replace('<', '\\u003c')
    folders_json = json.dumps([] if is_favorites else all_folders(root)).replace('<', '\\u003c')
    cur_dir_json = json.dumps(subdir).replace('<', '\\u003c')
    folders = [] if is_favorites else list_folders(root, subdir)
    n_img = sum(1 for m in media if not m["video"] and not m["model"])
    n_vid = sum(1 for m in media if m["video"])
    n_mod = sum(1 for m in media if m["model"])

    parts = []
    if folders:
        parts.append(f"{len(folders)} folder{'s' if len(folders) != 1 else ''}")
    if n_img:
        parts.append(f"{n_img} image{'s' if n_img != 1 else ''}")
    if n_vid:
        parts.append(f"{n_vid} video{'s' if n_vid != 1 else ''}")
    if n_mod:
        parts.append(f"{n_mod} 3D model{'s' if n_mod != 1 else ''}")
    count_text = ", ".join(parts) if parts else f"No media in {where}"

    cards = []
    for i, m in enumerate(media):
        name = m["name"]
        esc = escape(Path(name).name)
        ar = f'aspect-ratio:{m["dims"][0]}/{m["dims"][1]}'
        src_url = escape('/thumb/' + quote(name, safe='') + '?root=' + quote(m['root'], safe=''))
        star_cls = "star-btn favd" if m["fav"] else "star-btn"
        star_html = (
            f'<button class="{star_cls}" data-idx="{i}" '
            f'aria-label="Favorite {esc}" aria-pressed="{str(m["fav"]).lower()}" '
            f'onclick="event.stopPropagation();toggleFav({i})">&#9733;</button>'
        )
        if m["model"]:
            cards.append(
                f'<div class="card video-card model-card" data-idx="{i}" tabindex="0" aria-label="Open {esc}" onclick="cardClick({i})">'
                f'{star_html}'
                f'<div class="thumb-wrap">'
                f'<img src="{src_url}" loading="lazy" alt="{esc}" style="aspect-ratio:1">'
                f'</div>'
                f'<div class="label" title="{esc}">{esc}</div>'
                f'</div>'
            )
        elif m["video"]:
            cards.append(
                f'<div class="card video-card" data-idx="{i}" tabindex="0" aria-label="Open {esc}" onclick="cardClick({i})">'
                f'{star_html}'
                f'<div class="thumb-wrap">'
                f'<img src="{src_url}" loading="lazy" alt="{esc}" style="aspect-ratio:1">'
                f'<div class="play-icon">&#9654;</div>'
                f'</div>'
                f'<div class="label" title="{esc}">{esc}</div>'
                f'</div>'
            )
        else:
            cards.append(
                f'<div class="card" data-idx="{i}" tabindex="0" aria-label="Open {esc}" onclick="cardClick({i})">'
                f'{star_html}'
                f'<img src="{src_url}" loading="lazy" alt="{esc}" style="{ar}">'
                f'<div class="label" title="{esc}">{esc}</div>'
                f'</div>'
            )

    cards_html = "\n".join(cards) if cards else ("" if folders else "<p class='empty'>No images, videos, or subfolders here.</p>")
    folder_html = ''.join(
        f'<a class="folder" href="{escape(folder_url(root_key, f["dir"]))}">'
        f'<span aria-hidden="true">📁</span> {escape(f["name"])}</a>' for f in folders)
    navigation = ''
    if not is_favorites:
        crumbs = [f'<a href="{escape(folder_url(root_key))}">{"Downloads" if is_dl else escape(root_key)}</a>']
        trail = Path()
        for part in Path(subdir).parts:
            trail /= part
            crumbs.append(f'<a href="{escape(folder_url(root_key, trail.as_posix()))}">{escape(part)}</a>')
        up = ''
        if subdir:
            parent = Path(subdir).parent.as_posix()
            up = f'<a class="btn" href="{escape(folder_url(root_key, "" if parent == "." else parent))}">↑ Up</a>'
        navigation = f'<nav class="breadcrumbs" aria-label="Folder path">{up}' + '<span aria-hidden="true">/</span>'.join(crumbs) + f'</nav><p class="location">{where}</p>'

    switch_opts = []
    if is_favorites:
        switch_opts.append('<option value="__favorites__" selected disabled>&#9733; Favorites (current)</option>')
    switch_opts.append(f'<option value="downloads"{" selected" if root_key in ("downloads", "") else ""}>&#128193; Downloads</option>')
    for name in list_output_roots():
        esc_name = escape(name)
        sel = " selected" if root_key == name else ""
        switch_opts.append(f'<option value="{esc_name}"{sel}>&#128193; {esc_name}</option>')
    switch_html = "\n".join(switch_opts)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<script>try {{ document.documentElement.dataset.theme = localStorage.getItem('app-theme') || 'dark'; }} catch (_) {{}}
try {{ document.documentElement.dataset.view = localStorage.getItem('dl-view') || 'fill'; }} catch (_) {{ document.documentElement.dataset.view = 'fill'; }}
try {{ var _t = localStorage.getItem('dl-tile'); if (_t) document.documentElement.style.setProperty('--tile', _t + 'px'); }} catch (_) {{}}</script>
<style>
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ background: #1a1a1a; color: #e0e0e0; font-family: system-ui, sans-serif; min-height: 100vh; overflow-x: hidden; }}

  /* header */
  header {{ display: flex; align-items: center; justify-content: space-between;
            padding: 12px 20px; background: #242424; border-bottom: 1px solid #333;
            position: sticky; top: 0; z-index: 5; gap: 12px; }}
  h1 {{ font-size: 1rem; font-weight: 600; color: #ccc; white-space: nowrap; }}
  .meta {{ font-size: 0.8rem; color: #666; flex: 1; }}
  .btn {{ background: #333; border: 1px solid #444; color: #ccc; padding: 5px 13px;
          border-radius: 6px; cursor: pointer; font-size: 0.82rem; white-space: nowrap; }}
  .btn:hover {{ background: #444; }}
  .btn-ss {{ background: #1a3a5a; border-color: #2a6a9a; color: #7ab8e8; }}
  .btn-ss:hover {{ background: #2a4a7a; }}
  .hidden {{ display: none !important; }}
  select.btn {{ appearance: none; }}
  header {{ flex-wrap: wrap; }}
  select.btn {{ max-width: min(100%, 260px); }}
  a.btn {{ text-decoration: none; }}
  .breadcrumbs {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 10px 20px 2px; overflow-wrap: anywhere; }}
  .breadcrumbs a {{ color: #9ac8f5; }}
  .location {{ color: #aaa; font-size: .75rem; padding: 0 20px 6px; overflow-wrap: anywhere; }}
  .folders {{ display: flex; flex-wrap: wrap; gap: 6px; padding: 4px 20px 10px; }}
  .folders:empty {{ display: none; }}
  .folder {{ display: inline-flex; align-items: center; gap: 6px; padding: 3px 11px; border-radius: 999px; border: 1px solid #3a3a3a; background: #222; color: #b8b8b8; font-size: .78rem; line-height: 1.5; text-decoration: none; max-width: 100%; overflow-wrap: anywhere; }}
  .folder:hover {{ background: #303844; border-color: #9ac8f5; color: #e0e0e0; }}
  .folder span {{ font-size: .85rem; }}
  :focus-visible {{ outline: 2px solid #9ac8f5; outline-offset: 3px; }}
  .btn:disabled {{ opacity: .45; cursor: default; }}
  #theme-toggle {{ border-radius: 50%; width: 34px; height: 34px; padding: 0; transition: transform .3s ease; }}
  #theme-toggle:hover {{ transform: rotate(180deg); }}
  body, header, .folder, .card, .btn, .label {{ transition: background-color .3s, color .3s, border-color .3s; }}
  html[data-theme="light"] body {{ background: #f4f5f7; color: #222; }}
  html[data-theme="light"] header, html[data-theme="light"] .card, html[data-theme="light"] .folder {{ background: #fff; color: #222; border-color: #bbb; }}
  html[data-theme="light"] h1, html[data-theme="light"] .label, html[data-theme="light"] .location, html[data-theme="light"] .meta, html[data-theme="light"] .empty {{ color: #555; }}
  html[data-theme="light"] .btn {{ background: #e6eaf0; color: #222; border-color: #aab; }}
  html[data-theme="light"] .breadcrumbs a {{ color: #235886; }}

  /* grid */
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(var(--tile, 260px), 1fr));
           gap: 10px; padding: 14px; }}
  .card {{ position: relative; background: #242424; border: 1px solid #2e2e2e; border-radius: 8px;
           overflow: hidden; cursor: pointer; transition: border-color .15s, transform .15s; }}
  .card:hover {{ border-color: #555; transform: translateY(-2px); }}
  .card > img {{ width: 100%; height: calc(var(--tile, 260px) * .77); object-fit: cover; display: block; background: #111; }}
  .label {{ padding: 7px 10px; font-size: 0.7rem; color: #888; white-space: nowrap;
            overflow: hidden; text-overflow: ellipsis; }}
  .empty {{ padding: 60px; text-align: center; color: #444; grid-column: 1/-1; }}

  /* view modes: fill (crop), fit (whole image, letterboxed), masonry (native ratios) */
  .viewswitch {{ display: inline-flex; }}
  .viewswitch .btn {{ border-radius: 0; margin-left: -1px; padding: 5px 10px; }}
  .viewswitch .btn:first-child {{ border-radius: 6px 0 0 6px; margin-left: 0; }}
  .viewswitch .btn:last-child {{ border-radius: 0 6px 6px 0; }}
  .viewswitch .btn.active {{ background: #1a3a5a; border-color: #2a6a9a; color: #9ad0ff; position: relative; z-index: 1; }}
  html[data-theme="light"] .viewswitch .btn.active {{ background: #cfe3f7; border-color: #5a8fc0; color: #123a5e; }}
  html[data-view="fit"] .card > img, html[data-view="fit"] .video-card .thumb-wrap img {{ object-fit: contain; }}
  html[data-view="masonry"] .grid {{ display: block; column-width: var(--tile, 260px); column-gap: 10px; }}
  html[data-view="masonry"] .card {{ break-inside: avoid; margin-bottom: 10px; }}
  html[data-view="masonry"] .card > img {{ height: auto; }}
  html[data-view="masonry"] .video-card .thumb-wrap {{ height: auto; aspect-ratio: 1; }}
  html[data-view="masonry"] .video-card .thumb-wrap img {{ height: 100%; object-fit: contain; }}
  html[data-view="masonry"] .empty {{ column-span: all; }}

  /* favorite star */
  .star-btn {{ position: absolute; top: 6px; right: 6px; z-index: 2; width: 28px; height: 28px;
               border-radius: 50%; border: none; background: rgba(0,0,0,.55); color: rgba(255,255,255,.5);
               font-size: 1.05rem; cursor: pointer; display: flex; align-items: center; justify-content: center;
               transition: background .15s, color .15s; }}
  .star-btn:hover {{ background: rgba(0,0,0,.8); color: #ffd23f; }}
  .star-btn.favd {{ color: #ffd23f; }}
  #lb-fav {{ background: transparent; border: 1px solid #444; color: #999; font-size: 1rem; }}
  #lb-fav.favd {{ color: #ffd23f; border-color: #7a6420; }}

  /* video card */
  .video-card .thumb-wrap {{ position: relative; width: 100%; height: calc(var(--tile, 260px) * .77); background: #111; }}
  .video-card .thumb-wrap img {{ width: 100%; height: calc(var(--tile, 260px) * .77); object-fit: cover; display: block; }}
  .play-icon {{ position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%);
                width: 48px; height: 48px; background: rgba(0,0,0,.65); border-radius: 50%;
                display: flex; align-items: center; justify-content: center;
                font-size: 1.2rem; color: #fff; pointer-events: none; }}

  /* lightbox */
  #lb {{ position: fixed; inset: 0; background: rgba(0,0,0,.92); z-index: 100;
         display: flex; align-items: center; justify-content: center; }}
  #lb.hidden {{ display: none; }}

  #lb-prev, #lb-next {{ flex-shrink: 0; background: rgba(255,255,255,.07);
    border: none; color: #ccc; font-size: 2.4rem; cursor: pointer; padding: 0 18px;
    align-self: stretch; transition: background .15s; user-select: none; }}
  #lb-prev:hover, #lb-next:hover {{ background: rgba(255,255,255,.14); color: #fff; }}
  #lb-prev:disabled, #lb-next:disabled {{ opacity: .2; cursor: default; }}

  #lb-body {{ display: flex; flex-direction: column; align-items: center;
              max-width: calc(100vw - 120px); max-height: 100vh; overflow: hidden; }}
  #dlg {{ position: fixed; inset: 0; z-index: 300; background: rgba(0,0,0,.6); display: flex; align-items: center; justify-content: center; }}
  #dlg.hidden {{ display: none; }}
  #dlg-box {{ background: #1b1d22; border: 1px solid #353840; border-radius: 8px; padding: 18px 20px; width: min(440px, 92vw); color: #ddd; }}
  #dlg-box h3 {{ margin: 0 0 12px; font-size: 1rem; font-weight: 600; }}
  #dlg-box input, #dlg-box select {{ width: 100%; box-sizing: border-box; margin: 4px 0 10px; padding: 7px 8px; background: #111; color: #eee; border: 1px solid #3a3d45; border-radius: 5px; font: inherit; }}
  #dlg-box label {{ font-size: .8rem; color: #9aa; }}
  #dlg-msg {{ min-height: 1.2em; font-size: .8rem; color: #9ad0ff; margin-bottom: 8px; word-break: break-word; }}
  #dlg-msg.err {{ color: #f87171; }}
  #dlg-btns {{ display: flex; justify-content: flex-end; gap: 8px; }}
  #lb-model {{ display: none; width: min(92vw, 1500px); height: calc(100vh - 110px); background: #14161b; border-radius: 6px; --poster-color: transparent; }}
  #lb-img {{ max-width: 100%; max-height: calc(100vh - 80px); object-fit: contain; display: block; }}
  #lb-vid {{ max-width: 100%; max-height: calc(100vh - 80px); display: none; background: #000; outline: none; }}

  #lb-bar {{ width: 100%; display: flex; align-items: center; justify-content: space-between;
             padding: 10px 16px; gap: 8px; background: #1a1a1a; min-height: 52px; flex-shrink: 0; }}
  #lb-name {{ font-size: 0.78rem; color: #888; overflow: hidden; text-overflow: ellipsis;
              white-space: nowrap; flex: 1; min-width: 0; }}
  #lb-counter {{ font-size: 0.78rem; color: #555; white-space: nowrap; }}
  .lb-btn {{ background: #333; border: 1px solid #444; color: #ccc; padding: 5px 11px;
             border-radius: 6px; cursor: pointer; font-size: 0.82rem; white-space: nowrap; }}
  .lb-btn:hover {{ background: #444; }}
  #lb-del {{ background: #5a1a1a; border-color: #8b2020; color: #f87171; }}
  #lb-del:hover {{ background: #7a2020; }}
  #lb-ss-pause {{ background: #1a3a5a; border-color: #2a6a9a; color: #7ab8e8; }}
  #lb-ss-pause:hover {{ background: #2a4a7a; }}

  /* slideshow progress bar */
  #ss-bar {{ position: fixed; bottom: 0; left: 0; height: 3px; background: #4a9af8; width: 0; z-index: 110; }}

  #lb-close {{ position: fixed; top: 14px; right: 18px; background: rgba(255,255,255,.1);
               border: none; color: #ccc; font-size: 1.4rem; cursor: pointer; z-index: 110;
               width: 36px; height: 36px; border-radius: 50%; line-height: 36px; text-align: center; }}
  #lb-close:hover {{ background: rgba(255,255,255,.2); color: #fff; }}

  /* favorites view toggle */
  .btn-fav {{ background: #2e2610; border-color: #7a6420; color: #ffd23f; }}
  .btn-fav:hover {{ background: #3a3014; }}
  .btn-fav.active {{ background: #ffd23f; border-color: #ffd23f; color: #1a1a1a; }}
  html[data-theme="light"] .btn-fav {{ background: #fff6d8; border-color: #e0c34a; color: #8a6d00; }}
  html[data-theme="light"] .btn-fav.active {{ background: #ffd23f; border-color: #e0c34a; color: #1a1a1a; }}

  /* toolbar */
  .toolbar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 4px 20px 6px; }}
  .toolbar input.txt {{ width: 170px; cursor: text; }}
  .toolbar .size {{ display: inline-flex; align-items: center; gap: 6px; font-size: .75rem; color: #777; }}
  .toolbar .size input {{ width: 110px; accent-color: #4a9af8; }}
  #sel-btn.active {{ background: #1a3a5a; border-color: #2a6a9a; color: #9ad0ff; }}

  /* selection */
  .card.sel {{ border-color: #4a9af8; box-shadow: 0 0 0 2px #4a9af8; }}
  .card.sel::after {{ content: "✓"; position: absolute; top: 6px; left: 6px; width: 22px; height: 22px; border-radius: 50%;
                     background: #4a9af8; color: #fff; font-size: .8rem; display: flex; align-items: center; justify-content: center; z-index: 2; }}
  #selbar {{ position: fixed; bottom: 14px; left: 50%; transform: translateX(-50%); z-index: 20; display: flex; align-items: center; gap: 8px;
            padding: 8px 12px; background: #242424; border: 1px solid #444; border-radius: 10px; box-shadow: 0 4px 18px rgba(0,0,0,.5); }}
  #sel-count {{ font-size: .8rem; color: #aaa; padding-right: 4px; }}
  #sel-del {{ background: #5a1a1a; border-color: #8b2020; color: #f87171; }}

  #lb-keep[hidden] {{ display:none; }}
  #lb-keep[aria-pressed="true"] {{ color:#ffe1a1; border-color:#ac854d; }}
  /* lightbox info panel */
  #lb {{ --infow: min(380px, 40vw); }}
  #lb.info-open {{ padding-right: var(--infow); }}
  #lb.info-open #lb-body {{ max-width: calc(100vw - 120px - var(--infow)); }}
  #lb-info {{ position: fixed; top: 0; right: 0; bottom: 0; width: var(--infow); background: #1c1c1c; border-left: 1px solid #333;
             padding: 56px 16px 16px; overflow: auto; z-index: 105; font-size: .78rem; color: #bbb; }}
  #lb-info h4 {{ display: flex; justify-content: space-between; align-items: center; margin: 14px 0 4px; font-size: .68rem;
                text-transform: uppercase; letter-spacing: .04em; color: #777; font-weight: 600; }}
  #lb-info pre {{ white-space: pre-wrap; word-break: break-word; max-height: 240px; overflow: auto; background: #111; padding: 8px;
                 border-radius: 6px; font: .72rem ui-monospace, monospace; color: #ccc; }}
  #lb-info .cp {{ background: none; border: 1px solid #444; color: #999; border-radius: 4px; font-size: .68rem; padding: 1px 7px; cursor: pointer; text-transform: none; }}
  #lb-info .cp:hover {{ color: #fff; border-color: #777; }}
  #lb-info-btn.active {{ color: #9ad0ff; border-color: #2a6a9a; }}

  /* compare */
  #cmp {{ position: fixed; inset: 0; background: rgba(0,0,0,.96); z-index: 120; display: flex; }}
  #cmp-grid {{ display: grid; gap: 8px; padding: 8px; width: 100%; height: 100%; }}
  #cmp figure {{ display: flex; flex-direction: column; min-width: 0; min-height: 0; }}
  #cmp img, #cmp video {{ flex: 1; min-height: 0; width: 100%; object-fit: contain; }}
  #cmp figcaption {{ font-size: .75rem; color: #999; text-align: center; padding: 6px; }}
  #cmp-close {{ position: fixed; top: 10px; right: 14px; z-index: 130; background: rgba(255,255,255,.12); border: none; color: #ddd;
               width: 34px; height: 34px; border-radius: 50%; font-size: 1.1rem; cursor: pointer; }}
</style>
<script type="module" src="/static/model-viewer-4.4.0.min.js"></script>
</head>
<body>

<header>
  <h1>&#128193; {title}</h1>
  <a class="btn btn-fav{' active' if is_favorites else ''}" href="/?root={'downloads' if is_favorites else FAVORITES_KEY}" aria-pressed="{str(is_favorites).lower()}">{'&#10005; Exit Favorites' if is_favorites else '&#9733; Favorites'}</a>
  <select class="btn" id="root-switch" aria-label="Gallery location" title="Downloads and folders in ai_generated; open subfolders below" onchange="switchRoot(this.value)">
{switch_html}
  </select>
  <span class="meta" id="hdr-meta">{count_text}</span>
  <button class="btn btn-ss" id="ss-btn" {'disabled' if not media else ''} onclick="toggleSlideshow()">&#9654; Slideshow</button>
  <a class="btn" href="/exhibit-builder" target="_blank" rel="noopener">Exhibit builder</a>
  <button class="btn" onclick="location.reload()">&#8635; Refresh</button>
  <button class="btn" id="theme-toggle" aria-label="Toggle light or dark theme" onclick="toggleTheme()">☀️</button>
</header>

{navigation}
<div class="folders" aria-label="Subfolders">{folder_html}</div>
<div class="toolbar">
  <input id="q" class="btn txt" type="search" placeholder="Filter by name" aria-label="Filter by filename" oninput="applyView()">
  <select id="sort" class="btn" aria-label="Sort order" onchange="applyView()">
    <option value="new">Newest</option><option value="old">Oldest</option><option value="name">Name</option><option value="size">Largest</option>
  </select>
  <select id="kind" class="btn" aria-label="Media type" onchange="applyView()">
    <option value="all">All</option><option value="img">Images</option><option value="vid">Videos</option><option value="3d">3D</option>
  </select>
  <span class="viewswitch" role="group" aria-label="Thumbnail layout">
    <button class="btn" data-view="fill" title="Fill: crop to uniform tiles" onclick="setView('fill')">Fill</button>
    <button class="btn" data-view="fit" title="Fit: show the whole image in uniform tiles" onclick="setView('fit')">Fit</button>
    <button class="btn" data-view="masonry" title="Masonry: keep each image's own proportions" onclick="setView('masonry')">Masonry</button>
  </span>
  <label class="size">Size <input id="tile" type="range" min="120" max="520" step="10" value="260" aria-label="Thumbnail size" oninput="setTile(this.value)"></label>
  <button class="btn" id="sel-btn" onclick="toggleSelect()">Select</button>
</div>
<div id="selbar" class="hidden">
  <span id="sel-count">0 selected</span>
  <button class="btn" onclick="selectAllShown()">All shown</button>
  <button class="btn" id="sel-fav" onclick="bulkFav()">&#9733; Favorite</button>
  <button class="btn" id="sel-cmp" onclick="openCompare()" title="Select 2 to 4 to compare">Compare</button>
  <button class="btn" id="sel-ren" onclick="renameSel()">Rename</button>
  <button class="btn" id="sel-mov" onclick="moveSel()">Move</button>
  <button class="btn" id="sel-del" onclick="bulkDelete()">Delete</button>
</div>
<div id="dlg" class="hidden"><div id="dlg-box"><h3 id="dlg-title"></h3><div id="dlg-body"></div><div id="dlg-msg"></div><div id="dlg-btns"><button class="btn" onclick="dlgClose()">Cancel</button><button class="btn" id="dlg-ok">OK</button></div></div></div>
<div id="cmp" class="hidden"><button id="cmp-close" aria-label="Close compare" onclick="closeCompare()">&#10005;</button><div id="cmp-grid"></div></div>
<div class="grid" id="grid">
{cards_html}
</div>

<div id="lb" class="hidden">
  <button id="lb-close" onclick="closeLb()">&#10005;</button>
  <button id="lb-prev" onclick="navigate(-1)">&#8249;</button>
  <div id="lb-body">
    <img id="lb-img" src="" alt="">
    <video id="lb-vid" controls preload="metadata"></video>
    <model-viewer id="lb-model" camera-controls auto-rotate auto-rotate-delay="1500" shadow-intensity="1" exposure="1.1" interaction-prompt="none"></model-viewer>
    <div id="lb-bar">
      <span id="lb-name"></span>
      <span id="lb-counter"></span>
      <button id="lb-info-btn" class="lb-btn" onclick="toggleInfo()" title="Embedded prompt, size, path">&#9432; Info</button>
      <button id="lb-keep" class="lb-btn" type="button" aria-pressed="false" onclick="toggleGalleryPick()">Keep for exhibit</button>
      <button id="lb-fav" class="lb-btn" onclick="toggleFav(cur)">&#9733; Favorite</button>
      <button id="lb-ss-btn" class="lb-btn btn-ss" onclick="toggleSlideshow()">&#9654; Slideshow</button>
      <button id="lb-ss-pause" class="lb-btn hidden" onclick="toggleSsPause()">&#9646;&#9646; Pause</button>
      <button id="lb-ren" class="lb-btn" onclick="renameOne()">&#9998; Rename</button>
      <button id="lb-del" class="lb-btn" onclick="deleteMedia()">&#128465; Delete</button>
    </div>
  </div>
  <button id="lb-next" onclick="navigate(1)">&#8250;</button>
  <aside id="lb-info" class="hidden" aria-label="Image info"></aside>
</div>
<div id="ss-bar"></div>

<script>
  const mediaItems = {media_json};
  const folderCount = {len(folders)};
  const $ = function(id) {{ return document.getElementById(id); }};
  const grid = $('grid');
  const cards = Array.from(document.querySelectorAll('.card'));
  mediaItems.forEach(function(m) {{ m.deleted = false; m.shown = true; }});
  let order = [];
  let cur = 0;
  let selecting = false;
  const selected = new Set();

  /* theme */
  function updateThemeButton() {{
    $('theme-toggle').textContent = document.documentElement.dataset.theme === 'light' ? '🌙' : '☀️';
  }}
  function toggleTheme() {{
    const theme = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
    document.documentElement.dataset.theme = theme;
    try {{ localStorage.setItem('app-theme', theme); }} catch (_) {{}}
    updateThemeButton();
  }}
  updateThemeButton();

  /* layout mode + tile size */
  function setView(v) {{
    document.documentElement.dataset.view = v;
    try {{ localStorage.setItem('dl-view', v); }} catch (_) {{}}
    markView();
  }}
  function markView() {{
    const v = document.documentElement.dataset.view;
    document.querySelectorAll('.viewswitch .btn').forEach(function(b) {{
      const on = b.dataset.view === v;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', String(on));
    }});
  }}
  function setTile(v) {{
    document.documentElement.style.setProperty('--tile', v + 'px');
    try {{ localStorage.setItem('dl-tile', v); }} catch (_) {{}}
  }}
  markView();
  try {{ const t = localStorage.getItem('dl-tile'); if (t) $('tile').value = t; }} catch (_) {{}}

  function rq(p, item) {{ return p + '?root=' + encodeURIComponent(item.root); }}
  function switchRoot(key) {{ location.href = '/?root=' + encodeURIComponent(key); }}
  function baseName(n) {{ return n.split('/').pop(); }}

  /* sort + filter */
  function applyView() {{
    const q = $('q').value.trim().toLowerCase();
    const kind = $('kind').value;
    const sort = $('sort').value;
    try {{ localStorage.setItem('dl-sort', sort); }} catch (_) {{}}
    const idxs = [];
    mediaItems.forEach(function(m, i) {{ if (!m.deleted) idxs.push(i); }});
    idxs.sort(function(a, b) {{
      const x = mediaItems[a], y = mediaItems[b];
      if (sort === 'old') return x.mtime - y.mtime;
      if (sort === 'size') return y.size - x.size;
      if (sort === 'name') return baseName(x.name).localeCompare(baseName(y.name), undefined, {{numeric: true}});
      return y.mtime - x.mtime;
    }});
    order = [];
    idxs.forEach(function(i) {{
      const m = mediaItems[i];
      m.shown = (!q || baseName(m.name).toLowerCase().indexOf(q) !== -1) &&
                (kind === 'all' || kind === (m.model ? '3d' : (m.video ? 'vid' : 'img')));
      cards[i].classList.toggle('hidden', !m.shown);
      grid.appendChild(cards[i]);
      if (m.shown) order.push(i);
    }});
    updateMeta();
    updateSelbar();
  }}

  function updateMeta() {{
    const live = mediaItems.filter(function(m) {{ return !m.deleted; }});
    const shown = live.filter(function(m) {{ return m.shown; }});
    const ni = shown.filter(function(m) {{ return !m.video && !m.model; }}).length;
    const nm = shown.filter(function(m) {{ return m.model; }}).length;
    const nv = shown.length - ni - nm;
    const parts = [];
    if (folderCount) parts.push(folderCount + ' folder' + (folderCount !== 1 ? 's' : ''));
    if (ni) parts.push(ni + ' image' + (ni !== 1 ? 's' : ''));
    if (nv) parts.push(nv + ' video' + (nv !== 1 ? 's' : ''));
    if (nm) parts.push(nm + ' 3D model' + (nm !== 1 ? 's' : ''));
    let t = parts.join(', ') || (live.length ? 'No matches' : 'No media');
    if (shown.length !== live.length) t += ' (of ' + live.length + ')';
    $('hdr-meta').textContent = t;
    ssBtn.disabled = !order.length;
  }}

  /* lightbox */
  let ssActive = false;
  let ssPaused = false;
  let ssTimer = null;
  const SS_IMG_MS = 4000;
  const SS_VID_MAX_MS = 60000;

  const lb        = $('lb');
  const lbModel   = $('lb-model');
  const lbImg     = $('lb-img');
  const lbVid     = $('lb-vid');
  const lbName    = $('lb-name');
  const lbCtr     = $('lb-counter');
  const lbPrev    = $('lb-prev');
  const lbNext    = $('lb-next');
  const lbSsPause = $('lb-ss-pause');
  const lbSsBtn   = $('lb-ss-btn');
  const lbFav     = $('lb-fav');
  const lbInfo    = $('lb-info');
  const ssBtn     = $('ss-btn');
  const ssBar     = $('ss-bar');

  const galleryPickStorage = 'museum-gallery-picks-v1';
  function canGalleryKeep(item) {{
    return item && !item.video && /\\.(?:jpe?g|png|gif|webp|avif)$/i.test(item.name);
  }}
  function readGalleryPicks() {{
    try {{ const stored=JSON.parse(localStorage.getItem(galleryPickStorage)||'[]'); return Array.isArray(stored)?stored:[]; }}
    catch (_) {{ return []; }}
  }}
  function galleryPickURL(item) {{ return rq('/img/' + encodeURIComponent(item.name), item); }}
  function syncGalleryPick(item) {{
    const b=$('lb-keep'), allowed=canGalleryKeep(item);
    b.hidden=!allowed;
    const kept=allowed&&readGalleryPicks().some(function(p){{return p&&p.url===galleryPickURL(item)}});
    b.setAttribute('aria-pressed',kept?'true':'false');
    b.textContent=kept?'Kept for exhibit':'Keep for exhibit';
  }}
  function toggleGalleryPick() {{
    const item=mediaItems[cur];
    if(!canGalleryKeep(item))return;
    const url=galleryPickURL(item), list=readGalleryPicks();
    const index=list.findIndex(function(p){{return p&&p.url===url}});
    if(index>=0)list.splice(index,1);else list.push({{url:url,name:item.name}});
    try {{ localStorage.setItem(galleryPickStorage,JSON.stringify(list)); }}
    catch (_) {{ alert('This browser could not save exhibit picks. The original was not changed.'); }}
    syncGalleryPick(item);
  }}
  window.addEventListener('storage',function(e){{
    if(e.key===galleryPickStorage&&mediaItems[cur])syncGalleryPick(mediaItems[cur]);
  }});

  function openLb(idx) {{
    cur = idx;
    lb.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    render();
  }}

  function closeLb() {{
    stopSlideshow();
    lbVid.pause();
    lbVid.src = '';
    lbModel.removeAttribute('src');
    lb.classList.add('hidden');
    document.body.style.overflow = '';
  }}

  function render() {{
    const item = mediaItems[cur];
    lbVid.removeEventListener('ended', onVidEnded);
    clearSsTimer();

    if (item.model) {{
      lbImg.style.display = 'none';
      lbImg.src = '';
      lbVid.pause();
      lbVid.style.display = 'none';
      lbModel.style.display = 'block';
      lbModel.setAttribute('src', rq('/model/' + encodeURIComponent(item.name), item));
    }} else if (item.video) {{
      lbModel.style.display = 'none';
      lbModel.removeAttribute('src');
      lbImg.style.display = 'none';
      lbImg.src = '';
      lbVid.pause();
      lbVid.style.display = 'block';
      lbVid.poster = rq('/thumb/' + encodeURIComponent(item.name), item);
      lbVid.src = rq('/img/' + encodeURIComponent(item.name), item);
      lbVid.load();
      lbVid.play().catch(function() {{}});
    }} else {{
      lbModel.style.display = 'none';
      lbModel.removeAttribute('src');
      lbVid.pause();
      lbVid.src = '';
      lbVid.style.display = 'none';
      lbImg.style.display = 'block';
      lbImg.src = rq('/img/' + encodeURIComponent(item.name), item);
    }}

    const pos = order.indexOf(cur);
    lbName.textContent = item.name;
    lbCtr.textContent = (pos + 1) + ' / ' + order.length;
    lbPrev.disabled = pos <= 0;
    lbNext.disabled = pos < 0 || pos === order.length - 1;
    lbFav.classList.toggle('favd', !!item.fav);
    syncGalleryPick(item);
    if (!lbInfo.classList.contains('hidden')) loadInfo(item);

    if (ssActive && !ssPaused) scheduleNext(item.video);
  }}

  function navigate(dir) {{
    const pos = order.indexOf(cur) + dir;
    if (pos >= 0 && pos < order.length) openLb(order[pos]);
  }}

  /* info panel */
  let infoReq = 0;
  function toggleInfo() {{
    const open = lbInfo.classList.toggle('hidden') === false;
    lb.classList.toggle('info-open', open);
    $('lb-info-btn').classList.toggle('active', open);
    try {{ localStorage.setItem('dl-info', open ? '1' : '0'); }} catch (_) {{}}
    if (open) loadInfo(mediaItems[cur]);
  }}
  function fmtBytes(n) {{ return n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.round(n / 1024) + ' KB'; }}
  function copyText(t, btn) {{
    const done = function() {{
      if (!btn) return;
      const o = btn.textContent;
      btn.textContent = 'Copied';
      setTimeout(function() {{ btn.textContent = o; }}, 1200);
    }};
    if (navigator.clipboard && window.isSecureContext) {{ navigator.clipboard.writeText(t).then(done); return; }}
    const ta = document.createElement('textarea');
    ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try {{ document.execCommand('copy'); done(); }} catch (_) {{}}
    ta.remove();
  }}
  async function loadInfo(item) {{
    const my = ++infoReq;
    lbInfo.textContent = 'Loading…';
    let d;
    try {{
      const r = await fetch(rq('/meta/' + encodeURIComponent(item.name), item));
      if (!r.ok) throw new Error('bad');
      d = await r.json();
    }} catch (_) {{
      if (my === infoReq) lbInfo.textContent = 'No info available';
      return;
    }}
    if (my !== infoReq) return;
    lbInfo.textContent = '';
    const add = function(label, text, copy) {{
      const h = document.createElement('h4');
      h.textContent = label;
      if (copy) {{
        const b = document.createElement('button');
        b.className = 'cp'; b.textContent = 'Copy';
        b.onclick = function() {{ copyText(text, b); }};
        h.appendChild(b);
      }}
      const pre = document.createElement('pre');
      pre.textContent = text;
      lbInfo.appendChild(h);
      lbInfo.appendChild(pre);
    }};
    add('Path', d.path, true);
    const bits = [];
    if (d.width && d.height) bits.push(d.width + ' × ' + d.height);
    bits.push(fmtBytes(d.bytes));
    bits.push(new Date(d.mtime * 1000).toLocaleString());
    add('Details', bits.join(' · '));
    d.text.forEach(function(kv) {{ add(kv[0], kv[1], true); }});
    if (!d.text.length) add('Embedded text', 'None found');
  }}

  /* slideshow */
  function toggleSlideshow() {{
    if (!order.length) return;
    if (ssActive) stopSlideshow();
    else {{
      ssActive = true;
      ssPaused = false;
      updateSsButtons();
      lbSsPause.classList.remove('hidden');
      lbSsPause.textContent = '⏸ Pause';
      if (lb.classList.contains('hidden')) openLb(order[0]);
      else render();
    }}
  }}

  function stopSlideshow() {{
    if (!ssActive) return;
    ssActive = false;
    ssPaused = false;
    clearSsTimer();
    updateSsButtons();
    lbSsPause.classList.add('hidden');
  }}

  function updateSsButtons() {{
    const label = ssActive ? '■ Stop' : '▶ Slideshow';
    ssBtn.textContent = label;
    lbSsBtn.textContent = label;
  }}

  function toggleSsPause() {{
    if (!ssActive) return;
    if (ssPaused) {{
      ssPaused = false;
      lbSsPause.textContent = '⏸ Pause';
      if (mediaItems[cur].video) lbVid.play().catch(function() {{}});
      scheduleNext(mediaItems[cur].video);
    }} else {{
      ssPaused = true;
      lbSsPause.textContent = '▶ Resume';
      clearSsTimer();
      lbVid.pause();
    }}
  }}

  function clearSsTimer() {{
    if (ssTimer) {{ clearTimeout(ssTimer); ssTimer = null; }}
    lbVid.removeEventListener('ended', onVidEnded);
    ssBar.style.transition = 'none';
    ssBar.style.width = '0';
  }}

  function scheduleNext(isVideo) {{
    const ms = isVideo ? SS_VID_MAX_MS : SS_IMG_MS;
    if (isVideo) lbVid.addEventListener('ended', onVidEnded, {{once: true}});
    ssTimer = setTimeout(advanceSs, ms);
    requestAnimationFrame(function() {{
      ssBar.style.transition = 'width ' + ms + 'ms linear';
      ssBar.style.width = '100%';
    }});
  }}

  function onVidEnded() {{
    clearSsTimer();
    advanceSs();
  }}

  function advanceSs() {{
    ssTimer = null;
    if (!ssActive || ssPaused || !order.length) return;
    openLb(order[(order.indexOf(cur) + 1) % order.length]);
  }}

  /* favorite */
  async function toggleFav(idx) {{
    const item = mediaItems[idx];
    const res = await fetch(rq('/favorite/' + encodeURIComponent(item.name), item), {{method: 'POST'}});
    if (!res.ok) return;
    const data = await res.json();
    item.fav = data.favorited;
    const starBtn = document.querySelector('.star-btn[data-idx="' + idx + '"]');
    if (starBtn) {{
      starBtn.classList.toggle('favd', item.fav);
      starBtn.setAttribute('aria-pressed', String(item.fav));
    }}
    if (idx === cur) lbFav.classList.toggle('favd', item.fav);
  }}

  /* delete (permanent) */
  async function removeItem(i) {{
    const item = mediaItems[i];
    const res = await fetch(rq('/delete/' + encodeURIComponent(item.name), item), {{method: 'POST'}});
    if (!res.ok) return false;
    item.deleted = true;
    selected.delete(i);
    cards[i].remove();
    return true;
  }}

  async function deleteMedia() {{
    const item = mediaItems[cur];
    if (!confirm('Delete ' + item.name + '?')) return;
    const pos = order.indexOf(cur);
    if (!(await removeItem(cur))) {{ alert('Delete failed'); return; }}
    applyView();
    if (!order.length) {{ closeLb(); return; }}
    openLb(order[Math.min(Math.max(pos, 0), order.length - 1)]);
  }}

  /* multi-select */
  function cardClick(i) {{
    if (selecting) toggleSel(i); else openLb(i);
  }}
  function selList() {{ return order.filter(function(i) {{ return selected.has(i); }}); }}
  function toggleSel(i) {{
    if (selected.has(i)) selected.delete(i); else selected.add(i);
    cards[i].classList.toggle('sel', selected.has(i));
    updateSelbar();
  }}
  function clearSel() {{
    selected.forEach(function(i) {{ if (cards[i]) cards[i].classList.remove('sel'); }});
    selected.clear();
  }}
  function selectAllShown() {{
    order.forEach(function(i) {{ selected.add(i); cards[i].classList.add('sel'); }});
    updateSelbar();
  }}
  function toggleSelect() {{
    selecting = !selecting;
    if (!selecting) clearSel();
    $('sel-btn').classList.toggle('active', selecting);
    $('sel-btn').textContent = selecting ? 'Done' : 'Select';
    updateSelbar();
  }}
  const ALL_FOLDERS = {folders_json};
  const CUR_DIR = {cur_dir_json};
  function dlgOpen(title, bodyHtml, okLabel, onOk) {{
    $('dlg-title').textContent = title;
    $('dlg-body').innerHTML = bodyHtml;
    $('dlg-msg').textContent = '';
    $('dlg-msg').className = '';
    $('dlg-ok').textContent = okLabel;
    $('dlg-ok').onclick = async function() {{
      $('dlg-ok').disabled = true;
      try {{ await onOk(); }} finally {{ $('dlg-ok').disabled = false; }}
    }};
    $('dlg').classList.remove('hidden');
    $('dlg-body').onkeydown = function(e) {{ if (e.key === 'Enter') $('dlg-ok').click(); }};
    const f = $('dlg-body').querySelector('input,select');
    if (f) {{ f.focus(); if (f.select) f.select(); }}
  }}
  function dlgClose() {{ $('dlg').classList.add('hidden'); }}
  function dlgErr(t) {{ $('dlg-msg').textContent = t; $('dlg-msg').className = 'err'; }}
  async function postJson(path, root, obj) {{
    const r = await fetch(path + '?root=' + encodeURIComponent(root), {{
      method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(obj)
    }});
    let j = {{}};
    try {{ j = await r.json(); }} catch (e) {{}}
    if (!r.ok) throw new Error(j.error || ('Request failed (' + r.status + ')'));
    return j;
  }}
  function stem(n) {{ const b = baseName(n); const k = b.lastIndexOf('.'); return k > 0 ? b.slice(0, k) : b; }}
  function sameRoot(list) {{
    const roots = new Set(list.map(function(i) {{ return mediaItems[i].root; }}));
    return roots.size === 1 ? roots.values().next().value : null;
  }}
  function renameIdx(list) {{
    if (!list.length) return;
    const root = sameRoot(list);
    if (!root) {{ alert('Select files from one folder to rename them'); return; }}
    if (list.length === 1) {{
      const m = mediaItems[list[0]];
      dlgOpen('Rename file', '<label>New name (extension is kept)</label><input id="dlg-in" value="' + stem(m.name).replace(/&/g, '&amp;').replace(/"/g, '&quot;') + '">', 'Rename', async function() {{
        try {{ await postJson('/rename', root, {{name: m.name, new: $('dlg-in').value}}); location.reload(); }}
        catch (e) {{ dlgErr(e.message); }}
      }});
      return;
    }}
    const names = order.filter(function(i) {{ return list.indexOf(i) !== -1; }}).map(function(i) {{ return mediaItems[i].name; }});
    dlgOpen('Rename ' + names.length + ' files', '<label>Base name — files become “Base 001”, “Base 002”… in the current sort order</label><input id="dlg-in" value="">', 'Rename', async function() {{
      const base = $('dlg-in').value.trim();
      if (!base) {{ dlgErr('Enter a base name'); return; }}
      try {{ await postJson('/rename-seq', root, {{base: base, names: names}}); location.reload(); }}
      catch (e) {{ dlgErr(e.message); }}
    }});
  }}
  function renameSel() {{ renameIdx(selList()); }}
  function renameOne() {{ renameIdx([cur]); }}
  function moveSel() {{
    const list = selList();
    if (!list.length) return;
    const root = sameRoot(list);
    if (!root) {{ alert('Select files from one folder to move them'); return; }}
    let opts = '<option value="">(top level)</option>';
    ALL_FOLDERS.forEach(function(f) {{ opts += '<option value="' + f.replace(/"/g, '&quot;') + '"' + (f === CUR_DIR ? ' selected' : '') + '>' + f.replace(/</g, '&lt;') + '</option>'; }});
    dlgOpen('Move ' + list.length + ' file' + (list.length !== 1 ? 's' : ''),
      '<label>Destination folder</label><select id="dlg-dest">' + opts + '</select><label>…or create a new folder inside it</label><input id="dlg-new" placeholder="optional">',
      'Move', async function() {{
        try {{
          const r = await postJson('/move', root, {{names: list.map(function(i) {{ return mediaItems[i].name; }}), dest: $('dlg-dest').value, new_folder: $('dlg-new').value.trim()}});
          if (r.failed && r.failed.length) {{ alert(r.moved + ' moved; ' + r.failed.length + ' skipped (name already exists there)'); }}
          location.reload();
        }} catch (e) {{ dlgErr(e.message); }}
      }});
  }}
  function updateSelbar() {{
    const n = selList().length;
    $('selbar').classList.toggle('hidden', !selecting);
    $('sel-count').textContent = n + ' selected';
    $('sel-fav').disabled = n === 0;
    $('sel-del').disabled = n === 0;
    $('sel-ren').disabled = n === 0;
    $('sel-mov').disabled = n === 0;
    $('sel-cmp').disabled = n < 2 || n > 4;
  }}
  async function bulkFav() {{
    for (const i of selList()) {{ if (!mediaItems[i].fav) await toggleFav(i); }}
  }}
  async function bulkDelete() {{
    const l = selList();
    if (!l.length || !confirm('Permanently delete ' + l.length + ' file' + (l.length !== 1 ? 's' : '') + '?')) return;
    let fail = 0;
    for (const i of l) {{ if (!(await removeItem(i))) fail++; }}
    applyView();
    if (fail) alert(fail + ' could not be deleted');
  }}

  /* compare */
  function openCompare() {{
    const l = selList();
    if (l.length < 2 || l.length > 4) return;
    const box = $('cmp-grid');
    box.innerHTML = '';
    box.style.gridTemplateColumns = 'repeat(' + l.length + ', 1fr)';
    l.forEach(function(i) {{
      const m = mediaItems[i];
      const fig = document.createElement('figure');
      const el = document.createElement(m.video ? 'video' : 'img');
      el.src = rq((m.model ? '/thumb/' : '/img/') + encodeURIComponent(m.name), m);
      const cap = document.createElement('figcaption');
      cap.textContent = baseName(m.name);
      if (m.video) {{ el.controls = true; el.muted = true; }}
      else el.onload = function() {{ cap.textContent = baseName(m.name) + '  ' + el.naturalWidth + ' × ' + el.naturalHeight; }};
      fig.appendChild(el);
      fig.appendChild(cap);
      box.appendChild(fig);
    }});
    $('cmp').classList.remove('hidden');
  }}
  function closeCompare() {{
    $('cmp').classList.add('hidden');
    $('cmp-grid').innerHTML = '';
  }}

  document.addEventListener('keydown', function(e) {{
    if (e.target.matches('input, select, textarea')) return;
    if (!$('cmp').classList.contains('hidden')) {{ if (e.key === 'Escape') closeCompare(); return; }}
    if (e.target.matches('.card') && (e.key === 'Enter' || e.key === ' ')) {{
      e.preventDefault(); cardClick(Number(e.target.dataset.idx)); return;
    }}
    if (lb.classList.contains('hidden')) {{
      if (e.key === 'Escape' && selecting) toggleSelect();
      return;
    }}
    if (e.key === 'ArrowLeft')  navigate(-1);
    if (e.key === 'ArrowRight') navigate(1);
    if (e.key === 'Escape')     closeLb();
    if (e.key === ' ' && ssActive) {{ e.preventDefault(); toggleSsPause(); }}
  }});

  lb.addEventListener('click', function(e) {{ if (e.target === lb) closeLb(); }});

  /* init */
  try {{ const s = localStorage.getItem('dl-sort'); if (s) $('sort').value = s; }} catch (_) {{}}
  try {{
    if (localStorage.getItem('dl-info') === '1') {{
      lbInfo.classList.remove('hidden');
      lb.classList.add('info-open');
      $('lb-info-btn').classList.add('active');
    }}
  }} catch (_) {{}}
  applyView();
</script>
</body>
</html>""".encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def read_json(self) -> dict:
        try:
            n = min(int(self.headers.get("Content-Length", "0")), 2_000_000)
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def send_json(self, obj, status: int = 200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_bytes(self, data: bytes, mime: str):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def serve_file(self, src: Path):
        """Stream a file with HTTP range request support (required for video seeking)."""
        mime = mimetypes.guess_type(str(src))[0] or "application/octet-stream"
        file_size = src.stat().st_size
        range_hdr = self.headers.get("Range", "")

        if range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            parts = spec.split("-")
            start = int(parts[0]) if parts[0] else 0
            end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
            end = min(end, file_size - 1)
            length = end - start + 1
            self.send_response(206)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            with src.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    remaining -= len(chunk)
        else:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(file_size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            with src.open("rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break

    def root_for_request(self) -> tuple[str, Path] | None:
        parsed = urlparse(self.path)
        root_key = normalize_root_key(parse_qs(parsed.query).get("root", [""])[0])
        root = resolve_root(root_key)
        if root is None:
            return None
        return root_key, root

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/exhibit-builder":
            try:
                self.send_bytes(EXHIBIT_BUILDER.read_bytes(), "text/html; charset=utf-8")
            except (FileNotFoundError, PermissionError):
                self.send_error(404)
            return
        if path.startswith("/static/"):
            f = STATIC_DIR / Path(path[8:]).name
            if f.is_file():
                self.send_bytes(f.read_bytes(), "text/javascript; charset=utf-8" if f.suffix == ".js" else "application/octet-stream")
            else:
                self.send_error(404)
            return
        rr = self.root_for_request()
        if rr is None:
            self.send_error(404); return
        root_key, root = rr

        if path in ("/", "/index.html"):
            subdir = parse_qs(parsed.query).get('dir', [''])[0]
            if root_key == FAVORITES_KEY:
                if subdir:
                    self.send_error(404); return
            else:
                current = safe_path(subdir, root)
                if current is None or not current.is_dir():
                    self.send_error(404); return
                subdir = '' if not subdir or subdir == '.' else Path(subdir).as_posix()
            try:
                page = gallery_html(root_key, root, subdir)
            except OSError:
                self.send_error(404); return
            self.send_bytes(page, "text/html; charset=utf-8")
            return

        if root_key == FAVORITES_KEY:
            # asset routes always carry the item's real root; the aggregate
            # favorites key is only valid for rendering the index page.
            self.send_error(404); return

        if path.startswith("/thumb/"):
            src = safe_path(path[7:], root)
            if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
                self.send_error(404); return
            try:
                if src.suffix.lower() in MODEL_EXTS:
                    tp = make_model_thumb(src)
                elif src.suffix.lower() in VIDEO_EXTS:
                    tp = make_video_thumb(src)
                    if tp is None:
                        self.send_error(404); return
                else:
                    tp = make_thumb(src)
                self.send_bytes(tp.read_bytes(), "image/jpeg")
            except Exception:
                self.send_error(500)

        elif path.startswith("/img/"):
            src = safe_path(path[5:], root)
            if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
                self.send_error(404); return
            try:
                self.serve_file(src)
            except Exception:
                self.send_error(500)

        elif path.startswith("/model/"):
            src = safe_path(path[7:], root)
            if not src or not src.is_file() or src.suffix.lower() not in MODEL_EXTS:
                self.send_error(404); return
            try:
                self.serve_file(model_as_glb(src))
            except Exception:
                self.send_error(500)

        elif path.startswith("/meta/"):
            src = safe_path(path[6:], root)
            if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
                self.send_error(404); return
            try:
                self.send_bytes(json.dumps(file_meta(src)).encode(), "application/json")
            except Exception:
                self.send_error(500)

        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        rr = self.root_for_request()
        if rr is None:
            self.send_error(404); return
        root_key, root = rr
        if root_key == FAVORITES_KEY:
            self.send_error(404); return

        if path.startswith("/delete/"):
            src = safe_path(path[8:], root)
            if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
                self.send_error(404); return
            name = path[8:]
            src.unlink()
            with _fav_lock:
                favs = load_favorites()
                key = (normalize_root_key(root_key), name)
                if key in favs:
                    favs.discard(key)
                    save_favorites(favs)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        elif path == "/rename":
            body = self.read_json()
            src = safe_path(body.get("name", ""), root)
            new = clean_name(body.get("new", ""))
            if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS or not new:
                self.send_json({"error": "Invalid name"}, 400); return
            if new.lower().endswith(src.suffix.lower()):
                new = new[: -len(src.suffix)]
            dst = src.with_name(new + src.suffix)
            if dst == src:
                self.send_json({"name": body["name"]}); return
            if dst.exists():
                self.send_json({"error": "A file with that name already exists"}, 409); return
            src.rename(dst)
            rel_old = body["name"]
            rel_new = (Path(rel_old).parent / dst.name).as_posix()
            remap_favorites(root_key, [(rel_old, rel_new)])
            log_op("rename", root_key, [[rel_old, rel_new]])
            self.send_json({"name": rel_new})

        elif path == "/rename-seq":
            body = self.read_json()
            base = clean_name(body.get("base", ""))
            names = body.get("names", [])
            if not base or not names or len(names) > 5000:
                self.send_json({"error": "Need a base name and at least one file"}, 400); return
            srcs = [safe_path(n, root) for n in names]
            if any((p is None or not p.is_file() or p.suffix.lower() not in MEDIA_EXTS) for p in srcs):
                self.send_json({"error": "Invalid file in list"}, 400); return
            if len({p.parent for p in srcs}) != 1:
                self.send_json({"error": "Files must all be in the same folder"}, 400); return
            width = max(3, len(str(len(srcs))))
            targets = [p.with_name(f"{base} {i:0{width}d}{p.suffix.lower()}") for i, p in enumerate(srcs, 1)]
            mine = set(srcs)
            clash = [t.name for t in targets if t.exists() and t not in mine]
            if clash:
                self.send_json({"error": "Would overwrite existing file: " + clash[0]}, 409); return
            tmp = []
            stamp = str(int(time.time()))
            for i, p in enumerate(srcs):
                t = p.with_name(f".__rn_{stamp}_{i}{p.suffix}")
                p.rename(t)
                tmp.append(t)
            for t, dst in zip(tmp, targets):
                t.rename(dst)
            pairs = [[n, (Path(n).parent / d.name).as_posix()] for n, d in zip(names, targets)]
            remap_favorites(root_key, pairs)
            log_op("rename-seq", root_key, pairs)
            self.send_json({"renamed": len(pairs)})

        elif path == "/move":
            body = self.read_json()
            names = body.get("names", [])
            dest = (body.get("dest") or "").strip().strip("/")
            newf = body.get("new_folder")
            if newf:
                newf = clean_name(newf)
                if not newf:
                    self.send_json({"error": "Invalid folder name"}, 400); return
                dest = (Path(dest) / newf).as_posix() if dest else newf
            dst_dir = safe_path(dest, root) if dest else root.resolve()
            if dst_dir is None or not names:
                self.send_json({"error": "Invalid destination"}, 400); return
            if not dst_dir.exists() and newf:
                dst_dir.mkdir(parents=False)
            if not dst_dir.is_dir():
                self.send_json({"error": "Destination is not a folder"}, 400); return
            pairs, failed = [], []
            for n in names:
                src = safe_path(n, root)
                if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
                    failed.append(n); continue
                dst = dst_dir / src.name
                if dst.exists():
                    failed.append(n); continue
                src.rename(dst)
                pairs.append([n, (Path(dest) / src.name).as_posix() if dest else src.name])
            remap_favorites(root_key, pairs)
            log_op("move", root_key, pairs)
            self.send_json({"moved": len(pairs), "failed": failed})

        elif path.startswith("/favorite/"):
            name = path[10:]
            src = safe_path(name, root)
            if not src or not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
                self.send_error(404); return
            state = toggle_favorite(root_key, name)
            self.send_bytes(json.dumps({"favorited": state}).encode(), "application/json")

        else:
            self.send_error(404)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Downloads gallery → http://192.168.7.226:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")

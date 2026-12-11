#!/usr/bin/env python3
"""Copy documents from the Macs and udragon into Paperless's consume/ folder.

Originals are only ever COPIED (rsync from the Macs, cp locally); Paperless then moves the copies out of consume/.
Tags: first folder = the source ("odragon-iCloud", "cdragon-Documents", "udragon-Downloads"...), second = the top-level
folder inside it. Anything deeper is flattened into the filename ("Sub ~ Sub ~ file.pdf") so Paperless doesn't create a
tag for every nested folder. CSV/JSON are skipped on purpose (credential exports, tool dumps).

  python3 sweep_to_consume.py            # dry run: stage + report, move nothing into consume/
  python3 sweep_to_consume.py --apply    # stage + flatten into consume/
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

APPLY = "--apply" in sys.argv
HERE = Path(__file__).parent
STAGE = Path("/home/edq/paperless_stage")
CONSUME = HERE / "consume"
EXTS = ["pdf", "doc", "docx", "rtf", "odt", "txt", "md", "xls", "xlsx", "ppt", "pptx", "pages", "numbers", "key"]
SKIP_DIRS = ["XXX_DO_NOT_ENTER", "node_modules", ".git", "venv", ".venv", "site-packages", "__pycache__", ".Trash",
             "Library", "Applications", "knowledge-base", ".claude", ".codex", "Pods", "build", "dist"]
ICLOUD = "Library/Mobile Documents/com~apple~CloudDocs"
# (host, tag, remote relative path, extra excludes (rsync patterns anchored to the transfer root))
SOURCES = [
    ("odragon", "odragon-iCloud", ICLOUD, ["/Downloads/Personal", "/Downloads/AI PDFs", "/Downloads/Archives"]),
    ("odragon", "odragon-Documents", "Documents", []),
    ("odragon", "odragon-Desktop", "Desktop", []),
    ("odragon", "odragon-Downloads", "Downloads", []),
    ("cdragon", "cdragon-iCloud", ICLOUD, ["/Downloads/Personal", "/Downloads/AI PDFs", "/Downloads/Archives"]),
    ("cdragon", "cdragon-Documents", "Documents", []),
    ("cdragon", "cdragon-Desktop", "Desktop", []),
    ("cdragon", "cdragon-Downloads", "Downloads", []),
    (None, "udragon-Documents", "/home/edq/Documents", []),
    (None, "udragon-Desktop", "/home/edq/Desktop", []),
    (None, "udragon-Downloads", "/home/edq/Downloads", ["/3D"]),
]


def rsync(host, remote, dest, extra):
    args = ["rsync", "-a", "--prune-empty-dirs", "--ignore-errors"]
    if host:
        args += ["-e", "ssh -o ConnectTimeout=8"]
    for d in SKIP_DIRS + extra:
        args += ["--exclude", d]
    args += ["--exclude", ".*"]
    args += ["--include", "*/"]
    for e in EXTS:
        args += ["--include", "*." + "".join("[%s%s]" % (c.lower(), c.upper()) for c in e)]
    args += ["--exclude", "*"]
    src = ("%s:%s/" % (host, remote)) if host else remote.rstrip("/") + "/"
    args += [src, str(dest) + "/"]
    return subprocess.run(args, capture_output=True, text=True)


def flatten(tag, src_dir):
    n = 0
    out_root = CONSUME / tag
    for p in sorted(src_dir.rglob("*")):
        if not p.is_file():
            continue
        parts = p.relative_to(src_dir).parts
        if len(parts) == 1:
            target_dir, name = out_root, parts[0]
        else:
            target_dir = out_root / parts[0]
            name = " ~ ".join(parts[1:])
        target_dir.mkdir(parents=True, exist_ok=True)
        t = target_dir / name[-200:]
        i = 1
        while t.exists():
            i += 1
            t = target_dir / ("%s (%d)%s" % (Path(name).stem[-190:], i, Path(name).suffix))
        shutil.move(str(p), str(t))
        n += 1
    return n


total = 0
for host, tag, remote, extra in SOURCES:
    dest = STAGE / tag
    dest.mkdir(parents=True, exist_ok=True)
    r = rsync(host, remote, dest, extra)
    files = [p for p in dest.rglob("*") if p.is_file()]
    mb = sum(p.stat().st_size for p in files) / 1e6
    print("%-20s staged %5d files %8.1f MB  (rsync exit %d)" % (tag, len(files), mb, r.returncode), flush=True)
    if r.returncode not in (0, 23, 24):
        print("   ", r.stderr.strip()[:200], flush=True)
    if APPLY:
        total += flatten(tag, dest)
        shutil.rmtree(dest, ignore_errors=True)
print("moved into consume:", total if APPLY else "(dry run)")

#!/usr/bin/env python3
"""Cross-machine duplicate-file report (READ-ONLY: lists and hashes files, never moves or deletes anything).

  python3 scripts/dup_scan.py            # scans odragon, cdragon, udragon; writes the report
  python3 scripts/dup_scan.py --min-kb 50 --machines odragon udragon

Pass 1 lists (size, mtime, path) per machine; only sizes that occur more than once are hashed (sha256) in pass 2,
so big unique files are never read. iCloud Drive is one shared store seen by both Macs: the same relative path on
both counts as ONE file (the "sync twin"), not as a duplicate.
Report: ~/ai_generated/dup-report/dup_report_<date>.md and .json
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

ICLOUD = "Library/Mobile Documents/com~apple~CloudDocs"
SKIP_DIRS = {"XXX_DO_NOT_ENTER", "node_modules", ".git", "venv", ".venv", "site-packages", "__pycache__", "Pods",
             "build", "dist", "knowledge-base", "ai_generated", "models", ".cache", "snap", "miniconda3", "anaconda3",
             "miniforge3", ".Trash", "Applications", ".npm", ".nvm", ".local", ".config", ".docker", ".ollama",
             "paperless_hold", "paperless_stage", "Caches", "Containers", "venvs",
             # public-repo clones: their internal duplicates are noise, and re-cloning is the "backup"
             "GitHub", "github-repos", "llama.cpp"}
SKIP_SUFFIX = (".app", ".photoslibrary", ".musiclibrary", ".sparsebundle", ".imovielibrary", ".fcpbundle", ".xcodeproj",
               ".icloud", ".DS_Store", ".localized")


# ---------------------------------------------------------------- runs on the machine being scanned
def walk_files(home: Path, min_bytes: int):
    roots = [home / ICLOUD, home / "Documents", home / "Desktop", home / "Downloads", home / "Pictures",
             home / "Movies", home / "Music", home / "1Projects", home / "projects"]
    seen = set()
    for root in roots:
        if not root.is_dir() or root.is_symlink():
            continue
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".") and not d.endswith(SKIP_SUFFIX)]
            for f in fns:
                if f.startswith(".") or f.endswith(SKIP_SUFFIX):
                    continue
                p = os.path.join(dp, f)
                if p in seen:
                    continue
                seen.add(p)
                try:
                    st = os.stat(p, follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size >= min_bytes and os.path.isfile(p) and not os.path.islink(p):
                    yield p, st.st_size, st.st_mtime


def remote_list(min_bytes: int):
    home = Path.home()
    for p, size, mt in walk_files(home, min_bytes):
        if "3D" in Path(p).parts and str(home / "Downloads" / "3D") in p and sys.platform.startswith("linux"):
            continue  # udragon's copy of the Mac 3D folder is a known mirror
        print("%d\t%d\t%s" % (size, mt, os.path.relpath(p, home)))


def remote_hash():
    home = Path.home()
    for line in sys.stdin:
        rel = line.rstrip("\n")
        h = hashlib.sha256()
        try:
            with open(home / rel, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            print("%s\t%s" % (h.hexdigest(), rel), flush=True)
        except OSError:
            pass


# ---------------------------------------------------------------- coordinator
REMOTE_DIR = ".cache/dup_scan"


def ship(machine: str):
    """Copy this script into the Mac's cache folder (removed again at the end of the run)."""
    subprocess.run(["ssh", "-o", "ConnectTimeout=8", machine, "mkdir -p ~/%s && cat > ~/%s/dup_scan.py" % (REMOTE_DIR, REMOTE_DIR)],
                   input=Path(__file__).read_text(), text=True, capture_output=True)


def unship(machine: str):
    subprocess.run(["ssh", "-o", "ConnectTimeout=8", machine, "rm -rf ~/%s" % REMOTE_DIR], capture_output=True)


def run_on(machine: str, args: list[str], stdin: str = ""):
    if machine == "udragon":
        return subprocess.run([sys.executable, "-I", __file__, *args], input=stdin, capture_output=True, text=True)
    return subprocess.run(["ssh", "-o", "ConnectTimeout=8", machine, "python3 ~/%s/dup_scan.py %s" % (REMOTE_DIR, " ".join(args))],
                          input=stdin, capture_output=True, text=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-kb", type=int, default=10)
    ap.add_argument("--machines", nargs="+", default=["odragon", "cdragon", "udragon"])
    ap.add_argument("--remote-list", action="store_true")
    ap.add_argument("--remote-hash", action="store_true")
    ap.add_argument("--min-bytes", type=int, default=0)
    a = ap.parse_args()
    if a.remote_list:
        remote_list(a.min_bytes)
        return
    if a.remote_hash:
        remote_hash()
        return
    min_bytes = a.min_kb * 1024
    files = defaultdict(list)  # size -> [(machine, rel, mtime)]
    for m in a.machines:
        if m != "udragon":
            ship(m)
        r = run_on(m, ["--remote-list", "--min-bytes", str(min_bytes)])
        n = 0
        for line in r.stdout.splitlines():
            try:
                size, mt, rel = line.split("\t", 2)
            except ValueError:
                continue
            files[int(size)].append((m, rel, float(mt)))
            n += 1
        print("%-9s listed %6d files%s" % (m, n, "" if r.returncode == 0 else "  (exit %d: %s)" % (r.returncode, r.stderr.strip()[:120])), flush=True)
    cand = {s: v for s, v in files.items() if len(v) > 1}
    need = defaultdict(list)
    for s, v in cand.items():
        odr = {rel for m, rel, _ in v if m == "odragon" and rel.startswith(ICLOUD)}
        for m, rel, _ in v:
            if m == "cdragon" and rel in odr:
                continue  # same iCloud path + same size on odragon: it is the sync twin, hash it only once
            need[m].append(rel)
    print("size-collision candidates:", sum(len(v) for v in need.values()), "files to hash", flush=True)
    hashes = {}
    for m, rels in need.items():
        r = run_on(m, ["--remote-hash"], stdin="\n".join(rels) + "\n")
        got = 0
        for line in r.stdout.splitlines():
            try:
                h, rel = line.split("\t", 1)
            except ValueError:
                continue
            hashes[(m, rel)] = h
            got += 1
        print("%-9s hashed %d/%d" % (m, got, len(rels)), flush=True)
    for m in a.machines:
        if m != "udragon":
            unship(m)
    groups = defaultdict(list)
    for s, v in cand.items():
        for m, rel, mt in v:
            h = hashes.get((m, rel)) or (hashes.get(("odragon", rel)) if m == "cdragon" else None)
            if h:
                groups[(s, h)].append((m, rel, mt))
    report = []
    wasted = 0
    for (s, h), members in groups.items():
        logical = {}
        for m, rel, mt in members:
            key = ("iCloud", rel) if rel.startswith(ICLOUD) and m in ("odragon", "cdragon") else (m, rel)
            logical.setdefault(key, []).append(m)
        if len(logical) < 2:
            continue
        locs = [{"where": (k[0] if k[0] != "iCloud" else "iCloud (" + "+".join(sorted(set(ms))) + ")"),
                 "path": k[1].replace(ICLOUD + "/", "iCloud/")} for k, ms in sorted(logical.items(), key=lambda kv: str(kv[0]))]
        report.append({"size": s, "sha256": h, "copies": len(logical), "locations": locs})
        wasted += s * (len(logical) - 1)
    report.sort(key=lambda g: -g["size"] * (g["copies"] - 1))
    out = Path.home() / "ai_generated" / "dup-report"
    out.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d")
    (out / ("dup_report_%s.json" % day)).write_text(json.dumps(report, indent=1))
    lines = ["# Duplicate files across odragon, cdragon, udragon — %s" % day, "",
             "%d groups of identical files, %.2f GB reclaimable if each group kept one copy. Read-only report; nothing was changed." % (len(report), wasted / 1e9),
             "iCloud Drive paths seen on both Macs count as one file. Minimum size %d KB." % a.min_kb, ""]
    for g in report[:300]:
        lines.append("## %.1f MB × %d copies" % (g["size"] / 1e6, g["copies"]))
        for loc in g["locations"]:
            lines.append("- `%s` : %s" % (loc["where"], loc["path"]))
        lines.append("")
    (out / ("dup_report_%s.md" % day)).write_text("\n".join(lines))
    print("groups: %d | reclaimable: %.2f GB | report: %s" % (len(report), wasted / 1e9, out / ("dup_report_%s.md" % day)))


if __name__ == "__main__":
    main()

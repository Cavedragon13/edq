#!/usr/bin/env python3
"""Rename the files in each folder to "<folder name> 001.ext", "<folder name> 002.ext", ... (oldest first).

Meant for iCloud Drive > Downloads > Sorting, after you give a batch folder a real name. Pure stdlib, so it
runs on a Mac straight from udragon:

  ssh odragon python3 - [options] < /srv/containers/edq/scripts/rename_by_folder.py

Default is a DRY RUN (prints what would happen, changes nothing). Options:
  --root PATH        folder whose subfolders are processed (default: iCloud Downloads/Sorting)
  --folder NAME      only this subfolder (repeatable)
  --all              with --apply: process every subfolder that passes the checks
  --apply            actually rename (needs --all or at least one --folder)
  --include-placeholders   also rename folders still named like "I07 anime, gray (49)"
  --undo MANIFEST    reverse a previous --apply using its manifest file

Safety rules: only files directly inside a subfolder are touched; hidden files and iCloud placeholders are
skipped; folders still carrying the auto-generated "I07 ... (49)" name are skipped (so files never get named
after a placeholder); a folder whose files are already numbered correctly is left alone; nothing is ever
overwritten (renames go through temporary names and the whole folder is skipped on any conflict); every apply
writes an undo manifest to ~/.cache/downloads_cleanup/.
"""
import argparse
import json
import os
import re
import sys
import time

DEFAULT_ROOT = os.path.join(os.path.expanduser("~"), "Library", "Mobile Documents",
                            "com~apple~CloudDocs", "Downloads", "Sorting")
PLACEHOLDER = re.compile(r"^[IV]\d{2} .*\(\d+\)$")
LOG_DIR = os.path.join(os.path.expanduser("~"), ".cache", "downloads_cleanup")


def plan_folder(root, folder):
    """Return (renames, note). renames = [(old_name, new_name)] in final order, or [] if nothing to do."""
    path = os.path.join(root, folder)
    names = sorted(n for n in os.listdir(path) if os.path.isfile(os.path.join(path, n)))
    if any(n.endswith(".icloud") for n in names):
        return [], "has iCloud files that are not downloaded yet - skipped"
    names = [n for n in names if not n.startswith(".")]
    if not names:
        return [], "no files"
    names.sort(key=lambda n: (os.path.getmtime(os.path.join(path, n)), n.casefold()))
    width = max(3, len(str(len(names))))
    renames = []
    for i, old in enumerate(names, 1):
        ext = os.path.splitext(old)[1]
        renames.append((old, "%s %0*d%s" % (folder, width, i, ext.lower() if ext else "")))
    if all(old == new for old, new in renames):
        return [], "already numbered"
    targets = {new for _, new in renames}
    olds = {old for old, _ in renames}
    clash = [t for t in targets if t not in olds and os.path.exists(os.path.join(path, t))]
    if clash:
        return [], "conflict with existing file(s) %s - skipped" % clash[:2]
    return [(o, n) for o, n in renames if o != n], ""


def apply_folder(root, folder, renames):
    path = os.path.join(root, folder)
    stamp = "%d" % time.time()
    temps = []
    for i, (old, new) in enumerate(renames):
        tmp = ".__rename_%s_%d" % (stamp, i)
        os.rename(os.path.join(path, old), os.path.join(path, tmp))
        temps.append((tmp, new))
    for tmp, new in temps:
        os.rename(os.path.join(path, tmp), os.path.join(path, new))


def undo(manifest_path):
    entries = json.load(open(manifest_path))
    by_folder = {}
    for e in entries:
        by_folder.setdefault(e["root"] + "\0" + e["folder"], []).append(e)
    restored = 0
    for key, items in by_folder.items():
        root, folder = key.split("\0")
        path = os.path.join(root, folder)
        stamp = "%d" % time.time()
        tmps = []
        for i, e in enumerate(items):
            if not os.path.exists(os.path.join(path, e["new"])):
                print("missing, cannot undo:", folder, "/", e["new"])
                continue
            tmp = ".__undo_%s_%d" % (stamp, i)
            os.rename(os.path.join(path, e["new"]), os.path.join(path, tmp))
            tmps.append((tmp, e["old"]))
        for tmp, old in tmps:
            os.rename(os.path.join(path, tmp), os.path.join(path, old))
            restored += 1
    print("restored", restored, "file names")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--folder", action="append", default=[])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--include-placeholders", action="store_true")
    ap.add_argument("--undo")
    args = ap.parse_args()

    if args.undo:
        undo(args.undo)
        return
    if args.apply and not (args.all or args.folder):
        print("--apply needs --all or --folder NAME (run without --apply first to see the plan)")
        sys.exit(2)

    folders = sorted((d for d in os.listdir(args.root)
                      if os.path.isdir(os.path.join(args.root, d)) and not d.startswith(".")), key=str.casefold)
    if args.folder:
        missing = [f for f in args.folder if f not in folders]
        if missing:
            print("no such folder:", missing)
            sys.exit(2)
        folders = [f for f in folders if f in args.folder]

    manifest, todo, skipped = [], 0, []
    for folder in folders:
        if PLACEHOLDER.match(folder) and not args.include_placeholders:
            skipped.append((folder, "still has the auto-generated name - rename the folder first"))
            continue
        renames, note = plan_folder(args.root, folder)
        if note:
            skipped.append((folder, note))
            continue
        todo += len(renames)
        print("%s: %d files  e.g. %s  ->  %s" % (folder, len(renames), renames[0][0], renames[0][1]))
        if args.apply:
            apply_folder(args.root, folder, renames)
            manifest += [{"root": args.root, "folder": folder, "old": o, "new": n} for o, n in renames]

    print("-" * 60)
    print("%s %d files in %d folders" % ("RENAMED" if args.apply else "WOULD RENAME", todo,
                                            len({m["folder"] for m in manifest}) if args.apply else len(folders) - len(skipped)))
    placeholders = sum(1 for _, why in skipped if "auto-generated" in why)
    others = [(f, w) for f, w in skipped if "auto-generated" not in w]
    print("skipped: %d folders still auto-named, %d others" % (placeholders, len(others)))
    for f, w in others:
        print("   ", f, "-", w)
    if args.apply and manifest:
        os.makedirs(LOG_DIR, exist_ok=True)
        base = os.path.join(LOG_DIR, "rename_manifest_" + time.strftime("%Y%m%d_%H%M%S"))
        path, n = base + ".json", 1
        while os.path.exists(path):
            n += 1
            path = "%s_%d.json" % (base, n)
        json.dump(manifest, open(path, "w"), indent=1)
        print("undo with: python3 rename_by_folder.py --undo", path)


if __name__ == "__main__":
    main()

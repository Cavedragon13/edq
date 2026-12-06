#!/usr/bin/env python3
"""
automation_check.py — did the automations actually WORK, not just run?

Added 2026-11-06 after a week of silent failures nobody could see: CLAUDE.md/AGENTS.md deleted
and the deletion auto-committed; NAS backups empty for 6 nights (set -e abort); nightly_commit.sh
dying mid-loop every night since ~Oct 20; nothing pushed to GitHub since Oct 31; /verify unable
to run. Each one logged an error to a file nobody reads.

This checks OUTCOMES (a fresh "done" line, a non-empty backup on the NAS, nothing left
unpushed, protected files present), never exit codes. `health_check.py --all` (00:15) calls it
and puts every problem at the TOP of Conformance.md as [automation] items, which the overnight
agent (00:30) must fix before anything else. It also writes logs/automation_attention.md, which
CLAUDE.md tells every session to read at start. Problems that persist get a day count, so a
stuck failure gets louder instead of quieter.

Run by hand:  python3 scripts/automation_check.py        (exit 1 if anything is wrong)
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import re
import subprocess
import sys
import time
from pathlib import Path

BASE = Path("/srv/containers/edq")
LOGS = BASE / "logs"
ATTENTION = LOGS / "automation_attention.md"
STATE = LOGS / "automation_state.json"          # {problem key: first-seen date}
NAS_BACKUPS = Path("/mnt/ancalagon/Cavedragon/Drive/sys/claude")   # same share the backup mounts
VAULT_BACKUPS = Path("/mnt/ancalagon/Cavedragon/Drive/sys/vaultwarden")
DAY = 26          # hours: a daily cron job's log must be fresher than this
MIN_BACKUP_MB = 10

PROTECTED = ["CLAUDE.md", "AGENTS.md", ".mcp.json", "config/dragonsuite.json", "tasks/lessons.md"]

# (job, log file, max age in hours, regex that a SUCCESSFUL run leaves in its last lines, fix hint)
JOBS = [
    ("nightly_commit", "nightly_commit_cron.log", DAY, r"nightly_commit finished",
     "scripts/nightly_commit.sh died before its last step — read the end of the log for the failing command"),
    ("claude backup", "nightly_backup_cron.log", DAY, r"Claude Code backup finished",
     "scripts/backup_claude_files.sh aborted — read the end of the log"),
    ("vaultwarden backup", "vaultwarden_backup_cron.log", DAY, r"vaultwarden backup finished",
     "scripts/backup_vaultwarden.sh (02:20) — the password vault has NO other backup"),
    ("sync_skills", "sync_skills_cron.log", DAY, r"Skills sync complete", "scripts/sync_skills.sh"),
    ("kb_compiler", "kb_compiler.log", DAY, r"KB Compiler done", "scripts/kb_compiler.py"),
    ("cleanup_test_artifacts", "cleanup_artifacts.log", DAY, r"cleanup_test_artifacts done",
     "scripts/cleanup_test_artifacts.sh"),
    ("check_claude_sync", "check_claude_sync.log", DAY, r"Done\. Drifted/broken: 0",
     "a machine's ~/.claude/CLAUDE.md symlink is broken or the check did not finish"),
    ("machine_inventory", "machine_inventory.log", DAY, r"wrote .*machines\.md", "scripts/gen_machine_inventory.py"),
    ("publish_queue", "publish_queue_cron.log", DAY, r"Nothing to do|Processed|processed|Done",
     "scripts/process_publish_queue.sh"),
    ("weekly_update", "weekly_update_cron.log", 8 * 24, r"Weekly update complete", "scripts/weekly_update.sh (Sundays 03:30)"),
    ("lint_knowledge_base", "lint_kb_cron.log", 32 * 24, r"Done —", "scripts/lint_knowledge_base.sh (monthly)"),
]


def _age_h(p: Path) -> float:
    return (time.time() - p.stat().st_mtime) / 3600


def _tail(p: Path, n: int = 40) -> list[str]:
    try:
        return p.read_text(errors="ignore").splitlines()[-n:]
    except OSError:
        return []


def check_jobs() -> list[tuple[str, str]]:
    out = []
    for job, log, max_h, ok_re, hint in JOBS:
        p = LOGS / log
        if not p.exists():
            out.append((f"job:{job}", f"**{job}**: log `{log}` does not exist — has it ever run? ({hint})"))
            continue
        age = _age_h(p)
        if age > max_h:
            out.append((f"stale:{job}", f"**{job}**: last log activity {age:.0f}h ago (expected < {max_h}h) — "
                                        f"cron entry missing or the job hangs? ({hint})"))
            continue
        tail = _tail(p)
        if not any(re.search(ok_re, ln) for ln in tail):
            last = next((ln.strip() for ln in reversed(tail) if ln.strip()), "(empty)")
            out.append((f"job:{job}", f"**{job}**: last run did not reach its success line. "
                                      f"Last line: `{last[:160]}` — {hint}"))
        elif any("Traceback (most recent call last)" in ln for ln in tail[-15:]):
            out.append((f"crash:{job}", f"**{job}**: Python traceback at the end of `{log}` — {hint}"))
    return out


def _overnight_locked(directory: Path) -> bool:
    try:
        with (directory / ".lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def check_overnight_agent(now: dt.datetime | None = None) -> list[tuple[str, str]]:
    now = now or dt.datetime.now()
    out = []
    d = LOGS / "overnight_agent"
    logs = sorted(d.glob("20??-??-??.log"))
    if not logs:
        return [("overnight:none", "**overnight agent**: no run logs at all")]
    last = logs[-1]
    if _age_h(last) > DAY:
        out.append(("overnight:stale", f"**overnight agent**: last run log is {_age_h(last):.0f}h old"))
    locked = _overnight_locked(d)
    if locked and last.stem == now.date().isoformat() and now.time() < dt.time(4):
        return out
    if now.time() >= dt.time(4) and last.stem < now.date().isoformat():
        out.append(("overnight:missed", f"**overnight agent**: no log for {now.date()} after 04:00"))
    text = last.read_text(errors="ignore")
    markers = re.findall(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} (starting \(dry_run=[01]\)|finished rc=(\d+))$",
                         text, re.MULTILINE)
    if not markers or not markers[-1][1]:
        reason = "still running after 04:00" if locked else "missing the latest run's completion marker"
        out.append(("overnight:unfinished", f"**overnight agent**: {last.name} is {reason}"))
    elif markers[-1][1] != "0":
        out.append(("overnight:rc", f"**overnight agent**: last run exited rc={markers[-1][1]} — see {last}"))
    report = Path.home() / "knowledge-base/Dragonsuite/Overnight" / f"{last.stem}.md"
    report_text = report.read_text(errors="ignore") if report.exists() else ""
    if not report_text.strip() or any(marker in report_text for marker in
                                      ("did not complete its morning report", "without writing a report")):
        out.append(("overnight:noreport", f"**overnight agent**: {last.stem} run ended without its report "
                                          "(quit early — e.g. 'waiting on a background task')"))
    if not (d / f"{last.stem}.jsonl").exists() and last.stem >= "2026-11-07":
        out.append(("overnight:notranscript", f"**overnight agent**: no transcript `{last.stem}.jsonl` — "
                                              "unattended runs must leave one (overnight_agent.sh)"))
    return out


def check_protected() -> list[tuple[str, str]]:
    return [(f"protected:{f}", f"**{f}** is missing from /srv/containers/edq — sessions and the overnight "
                               "agent run without it. Restore: `git checkout HEAD -- " + f + "`")
            for f in PROTECTED if not (BASE / f).exists()]


def check_backup() -> list[tuple[str, str]]:
    try:
        dirs = sorted(p for p in NAS_BACKUPS.iterdir() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name))
    except OSError as e:
        return [("backup:nas", f"**claude backup**: cannot read {NAS_BACKUPS} ({e.strerror}) — NAS unreachable?")]
    good = []
    for p in reversed(dirs[-10:]):
        size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        if size >= MIN_BACKUP_MB * 1e6:
            good.append(p.name)
            break
    if not good:
        return [("backup:empty", f"**claude backup**: no backup ≥{MIN_BACKUP_MB}MB in the last 10 folders on the NAS")]
    out = []
    age_days = (dt.date.today() - dt.date.fromisoformat(good[0])).days
    if age_days > 1:
        out.append(("backup:old", f"**claude backup**: newest complete NAS backup is {good[0]} ({age_days} days old); "
                                  "newer folders are empty or missing"))
    vw = sorted(VAULT_BACKUPS.glob("vaultwarden_*.tar.gz.gpg"), key=lambda p: p.stat().st_mtime) \
        if VAULT_BACKUPS.is_dir() else []
    if not vw:
        out.append(("backup:vault-none", f"**vaultwarden backup**: no archives in {VAULT_BACKUPS}"))
    elif _age_h(vw[-1]) > DAY or vw[-1].stat().st_size < 10_000:
        out.append(("backup:vault-old", f"**vaultwarden backup**: newest archive `{vw[-1].name}` is "
                                        f"{_age_h(vw[-1]):.0f}h old / {vw[-1].stat().st_size:,} bytes"))
    return out


def _git(*args) -> str:
    return subprocess.run(["git", "-C", str(BASE), *args], capture_output=True, text=True).stdout.strip()


def check_git() -> list[tuple[str, str]]:
    out = []
    oldest = _git("log", "--format=%ct", "--reverse", "origin/master..master").splitlines()
    if oldest:
        age_d = (time.time() - int(oldest[0])) / 86400
        if age_d > 1.2:
            out.append(("git:unpushed", f"**edq repo**: {len(oldest)} commit(s) not on GitHub, oldest "
                                        f"{age_d:.0f} days — nightly push not happening"))
    # Project repos that opted in to nightly push (git config dragonsuite.push true) must stay pushed too.
    for repo in (BASE / "docker").glob("*/.git"):
        r = repo.parent
        if subprocess.run(["git", "-C", str(r), "config", "--get", "dragonsuite.push"],
                          capture_output=True, text=True).stdout.strip() != "true":
            continue
        pending = subprocess.run(["git", "-C", str(r), "log", "--format=%ct", "--reverse", "origin/master..master"],
                                 capture_output=True, text=True).stdout.split()
        if pending and (time.time() - int(pending[0])) / 86400 > 1.2:
            out.append((f"git:unpushed:{r.name}", f"**{r.relative_to(BASE)}**: {len(pending)} commit(s) not pushed "
                                                  "to its private remote — nightly push not happening"))
    n_untracked = len(_git("ls-files", "--others", "--exclude-standard").splitlines())
    if n_untracked > 5000:
        out.append(("git:untracked", f"**edq repo**: {n_untracked:,} untracked files — gstack /verify times out "
                                     "above a few thousand; add the bulky folder to .gitignore"))
    for name in ("nightly_commit_attention.md", "weekly_update_attention.md"):
        p = LOGS / name
        if p.exists() and _age_h(p) > 3 * 24:
            out.append((f"stale-attention:{name}", f"**{name}** has not been rewritten for {_age_h(p) / 24:.0f} days "
                                                   "— the job that owns it is not reaching its end"))
    return out


def check_core_services() -> list[tuple[str, str]]:
    """The home services Ed called important (2026-11-06): Vaultwarden, Pi-hole, Home Assistant.
    Checked by using them, not by an open port. None of them is a Dragonsuite registry service with a
    launcher, so nothing else watched Vaultwarden at all."""
    import socket
    import urllib.request
    out = []
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/alive", timeout=5) as r:
            if r.status != 200:
                raise OSError(f"HTTP {r.status}")
    except Exception as e:
        out.append(("core:vaultwarden", f"**Vaultwarden** (udragon snap, 127.0.0.1:8000) is not answering: {e} — "
                                        "`sudo snap restart vaultwarden`; the password vault is down"))
    # Pi-hole: send a real DNS query for a stable name to udragon's LAN address.
    q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x06google\x03com\x00\x00\x01\x00\x01"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(5)
        s.sendto(q, ("192.168.7.226", 53))
        resp = s.recv(512)
        if resp[:2] != b"\x12\x34" or (resp[3] & 0x0F) != 0:
            raise OSError(f"bad DNS reply (rcode {resp[3] & 0x0F})")
    except Exception as e:
        out.append(("core:pihole", f"**Pi-hole** DNS on 192.168.7.226:53 failed: {e} — "
                                   "`docker compose --env-file /srv/containers/edq/.env up -d` in docker/pihole/"))
    finally:
        s.close()
    try:
        with urllib.request.urlopen("http://127.0.0.1:8123/manifest.json", timeout=5) as r:
            if r.status != 200:
                raise OSError(f"HTTP {r.status}")
    except Exception as e:
        out.append(("core:homeassistant", f"**Home Assistant** (8123) is not answering: {e} — "
                                          "`docker compose up -d` in docker/homeassistant/"))
    return out


def collect() -> list[tuple[str, str]]:
    return (check_protected() + check_core_services() + check_jobs() + check_overnight_agent()
            + check_backup() + check_git())


def with_age(problems: list[tuple[str, str]]) -> list[str]:
    """Attach 'failing for N days' using a first-seen record; forget keys that cleared."""
    today = dt.date.today().isoformat()
    try:
        seen = json.loads(STATE.read_text())
    except (OSError, ValueError):
        seen = {}
    seen = {k: v for k, v in seen.items() if k in {k for k, _ in problems}}
    lines = []
    for key, text in problems:
        first = seen.setdefault(key, today)
        days = (dt.date.today() - dt.date.fromisoformat(first)).days
        lines.append(text + (f" — **failing {days + 1} days (since {first})**" if days else " — new today"))
    STATE.write_text(json.dumps(seen, indent=1, sort_keys=True))
    return lines


def write_attention(lines: list[str]) -> None:
    if not lines:
        ATTENTION.unlink(missing_ok=True)
        return
    ATTENTION.write_text(
        f"# Automations failing — {dt.datetime.now():%Y-%m-%d %H:%M}\n\n"
        "Written by `scripts/automation_check.py` (via health_check, 00:15). The overnight agent fixes these\n"
        "first; anything it is not allowed to fix lands in its morning report under Needs Ed.\n\n"
        + "\n".join(f"- {ln}" for ln in lines) + "\n")


def main() -> int:
    lines = with_age(collect())
    write_attention(lines)
    print("\n".join(f"- {ln}" for ln in lines) if lines else "All automations healthy.")
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())

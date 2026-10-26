#!/usr/bin/env python3
"""alchi (अल्छी, "lazy" in Nepali): writes your standup and timesheet so you don't have to.

It reads what you actually did (git commits and recently edited files across your
project folders), asks a small open-weight model running locally (Gemma 3 1B via
Ollama) to summarize each project, and prints notes you can paste straight into chat.
Nothing leaves your machine. Python standard library only.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

OLLAMA = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
MODEL = os.environ.get("ALCHI_MODEL", "gemma3:1b")
LEDGER = Path.home() / ".alchi" / "ledger.json"

# What writing it by hand would have cost, used for the "time saved" counter
MINUTES_SAVED = {"standup": 10, "week": 30}

SKIP_DIRS = {
    ".git", "node_modules", "venv", ".venv", "env", "__pycache__", "dist", "build",
    ".next", ".nuxt", "target", ".cache", ".idea", ".vscode", "chroma_db", ".turbo",
    "coverage", ".pytest_cache", ".mypy_cache", "vendor", "Pods",
}
SKIP_SUFFIXES = {".pyc", ".log", ".lock", ".sqlite3", ".db", ".bin", ".map", ".tmp"}
SKIP_NAMES = {".DS_Store", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"}

# Two edits closer than this belong to the same work session
SESSION_GAP = 45 * 60
# Time credited before the first event of a session (reading, thinking, setup)
SESSION_LEAD = 15 * 60

MAX_COMMITS = 25
MAX_FILES = 30
# Files that get looked inside for titles, headings and function names
TEXT_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".md", ".vue", ".svelte",
                 ".go", ".rs", ".java", ".kt", ".swift", ".rb", ".php", ".css", ".txt"}
# Only Markdown, where '#' starts a heading rather than a comment
MD_HEADING = re.compile(r"^#{1,3} +(.{3,80})$", re.M)
SIGNAL_PATTERNS = [
    re.compile(r"<title>([^<]{3,80})</title>", re.I),
    re.compile(r"<h[1-3][^>]*>([^<]{3,80})</h[1-3]>", re.I),
    re.compile(r"^\s*(?:async\s+)?def +(\w{3,})", re.M),
    re.compile(r"^\s*class +(\w{3,})", re.M),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+(\w{3,})", re.M),
    re.compile(r"^\s*export\s+(?:const|let)\s+(\w{3,})\s*=", re.M),
]


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------- time window ----------

def window_start(mode, days, now):
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if days:
        return midnight - dt.timedelta(days=days - 1)
    if mode == "week":
        return midnight - dt.timedelta(days=6)
    # A Monday standup covers Friday onwards, a Sunday one covers Friday too
    back = {0: 3, 6: 2}.get(now.weekday(), 1)
    return midnight - dt.timedelta(days=back)


# ---------- collecting activity ----------

def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else ""


def git_commits(repo, since):
    email = git(repo, "config", "user.email").strip()
    args = ["log", "--all", "--no-merges", f"--since={since.isoformat()}",
            "--format=%x1e%at%x1f%s", "--shortstat"]
    if email:
        args.append(f"--author={email}")
    commits = []
    for record in git(repo, *args).split("\x1e")[1:]:
        head, _, stat = record.partition("\n")
        ts, _, subject = head.partition("\x1f")
        commits.append({"ts": int(ts), "subject": subject.strip(), "stat": stat.strip()})
    return commits


def git_uncommitted(repo):
    lines = git(repo, "status", "--porcelain").splitlines()
    return [line[3:].strip() for line in lines if line.strip()]


def edited_files(project, since_ts):
    """Files under project modified after since_ts, as (mtime, relative path)."""
    found = []
    for dirpath, dirnames, filenames in os.walk(project):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name in SKIP_NAMES or Path(name).suffix in SKIP_SUFFIXES:
                continue
            path = Path(dirpath) / name
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= since_ts:
                found.append((mtime, str(path.relative_to(project))))
    found.sort()
    return found


def file_signals(project, rel, limit=6):
    """A few real facts from inside an edited file: its title, headings, function names."""
    path = project / rel
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return []
    try:
        text = path.read_text(errors="ignore")[:40_000]
    except OSError:
        return []
    found = []
    patterns = [MD_HEADING] if path.suffix.lower() == ".md" else SIGNAL_PATTERNS
    for pattern in patterns:
        for match in pattern.findall(text):
            item = " ".join(match.split())
            if item and item not in found:
                found.append(item)
    return found[:limit]


def project_blurb(project):
    """First meaningful README line, so the model knows what the project is."""
    for name in ("README.md", "README.MD", "readme.md", "README.txt", "README"):
        readme = project / name
        if readme.is_file():
            for line in readme.read_text(errors="ignore").splitlines():
                line = line.strip("# ").strip()
                if len(line) > 15 and not line.startswith(("!", "[", "<", "```")):
                    return line[:200]
    return ""


def find_projects(roots):
    projects = []
    for root in roots:
        root = Path(root).expanduser().resolve()
        if (root / ".git").exists():
            projects.append(root)
            continue
        for child in sorted(root.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and child.name not in SKIP_DIRS:
                projects.append(child)
    return projects


def collect(project, since):
    since_ts = since.timestamp()
    is_git = (project / ".git").exists()
    commits = git_commits(project, since) if is_git else []
    files = edited_files(project, since_ts)
    if not commits and not files:
        return None
    uncommitted = git_uncommitted(project) if is_git else []
    events = sorted([c["ts"] for c in commits] + [m for m, _ in files])
    # Without commit messages the model only has file names to go on, and a 1B model will
    # fill that gap with invented features, so give it what is actually in the files
    signals = {} if commits else {
        rel: sig for _, rel in files[-8:] if (sig := file_signals(project, rel))}
    return {
        "name": project.name,
        "signals": signals,
        "blurb": project_blurb(project),
        "git": is_git,
        "commits": commits,
        "files": [f for _, f in files],
        "uncommitted": uncommitted,
        "seconds": estimate_seconds(events),
    }


def estimate_seconds(events):
    """Group timestamps into work sessions and add up how long each one lasted."""
    if not events:
        return 0
    total, start, last = 0, events[0], events[0]
    for ts in events[1:]:
        if ts - last > SESSION_GAP:
            total += last - start + SESSION_LEAD
            start = ts
        last = ts
    return total + last - start + SESSION_LEAD


# ---------- the model ----------

SYSTEM = (
    "You turn a developer's raw activity log into standup notes. "
    "Use only the facts in the log; never invent features, numbers or names. "
    "'done' holds 1 or 2 short past-tense items (max 14 words each), plain English, "
    "describing the work rather than listing file names. "
    "'next' is one likely next step based on unfinished work (max 12 words). "
    "When there are no commits, say which page, file or feature was worked on, "
    "e.g. 'Worked on the footer and home page'. "
    "No emojis, no project name at the start of items."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "array", "items": {"type": "string"}},
        "next": {"type": "string"},
    },
    "required": ["done", "next"],
}


def activity_text(p):
    lines = [f"Project: {p['name']}"]
    if p["blurb"]:
        lines.append(f"About: {p['blurb']}")
    if p["commits"]:
        lines.append("Commits (oldest first):")
        for c in reversed(p["commits"][:MAX_COMMITS]):
            lines.append(f"- {c['subject']}")
    # Commit messages say more than file names, so files are only shown when there are none
    if p["files"] and not p["commits"]:
        shown = p["files"][-MAX_FILES:]
        more = len(p["files"]) - len(shown)
        lines.append("Files edited: " + ", ".join(shown) + (f" (+{more} more)" if more > 0 else ""))
        for rel, sig in p.get("signals", {}).items():
            lines.append(f"Names and headings found in {rel} (page content, not tasks): "
                         + "; ".join(sig))
    if p["uncommitted"]:
        lines.append(f"Uncommitted changes in {len(p['uncommitted'])} files: "
                     + ", ".join(p["uncommitted"][:10]))
    return "\n".join(lines)


# One worked example; a 1B model copies an example far more faithfully than it follows rules
EXAMPLE_IN = """Project: shop-api
About: REST API for a small online shop
Commits (oldest first):
- Add Stripe webhook handler
- Retry failed webhook deliveries with backoff
- Fix tax rounding for NPR prices
Uncommitted changes in 2 files: src/refunds.ts, tests/refunds.test.ts"""
EXAMPLE_OUT = json.dumps({
    "done": ["Added Stripe webhooks with retries for failed deliveries",
             "Fixed tax rounding for NPR prices"],
    "next": "Finish and test the refunds flow",
})

STOPWORDS = set("""about added adding after again build built change changed changes
cleaned created creating fixed fixes improve improved improving initial update updated
updates updating started starting working worked worked added basic simple small first
completed complete finish finished making implemented implement their there these those
which while would could should other using where""".split())


def grounded(item, source):
    """True when most of the item's key words appear somewhere in the activity log."""
    words = [w for w in re.findall(r"[a-z]{5,}", item.lower()) if w not in STOPWORDS]
    if not words:
        return True
    haystack = source.lower()
    hits = sum(1 for w in words if w[:5] in haystack)
    return hits / len(words) >= 0.6


def clean(item):
    return str(item).strip().strip('"\'[]{}').strip().rstrip(".")


def ask_model(text):
    body = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": EXAMPLE_IN},
            {"role": "assistant", "content": EXAMPLE_OUT},
            {"role": "user", "content": text},
        ],
        "format": SCHEMA,
        "stream": False,
        # Small context and short answers keep a 1B model fast and light on RAM;
        # keep_alive unloads it a minute after the last project so the Mac gets its memory back
        "options": {"temperature": 0.2, "num_ctx": 2048, "num_predict": 160},
        "keep_alive": "1m",
    }
    req = urllib.request.Request(f"{OLLAMA}/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        content = json.load(resp)["message"]["content"]
    data = json.loads(content)
    done = [clean(d) for d in data.get("done", []) if clean(d)]
    kept = []
    for item in done[:2]:
        if grounded(item, text):
            kept.append(item)
        else:
            log(f"    dropped, not in your activity: \"{item}\"")
    nxt = clean(data.get("next", ""))
    if nxt and not grounded(nxt, text):
        log(f"    dropped, not in your activity: \"{nxt}\"")
        nxt = ""
    return kept, nxt


def fallback_summary(p):
    """Used when the model is unavailable: commit subjects, or the files touched."""
    if p["commits"]:
        return [c["subject"] for c in p["commits"][:2]], ""
    sig = [x for v in p.get("signals", {}).values() for x in v]
    if sig:
        return ["Worked on " + ", ".join(sig[:3])], ""
    names = sorted({Path(f).name for f in p["files"]})
    return ["Edited " + ", ".join(names[:4]) + (" and more" if len(names) > 4 else "")], ""


def summarize(projects, use_model=True):
    model_ok = use_model
    for p in projects:
        started = time.time()
        if model_ok:
            try:
                p["done"], p["next"] = ask_model(activity_text(p))
                log(f"  {p['name']}: summarized in {time.time() - started:.1f}s")
                if p["done"]:
                    continue
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                log(f"  Ollama not reachable at {OLLAMA} ({e}); using raw commit messages.")
                log(f"  Start it with `ollama serve` and `ollama pull {MODEL}`.")
                model_ok = False
            except (json.JSONDecodeError, KeyError) as e:
                log(f"  {p['name']}: model reply was not usable ({e}); using raw activity.")
        p["done"], p["next"] = fallback_summary(p)


# ---------- output ----------

def hours(seconds):
    h = round(seconds / 3600 * 4) / 4  # nearest quarter hour
    return f"{h:g}h"


def render_standup(projects, now, since, blockers):
    span = f"since {since:%a %d %b}"
    out = [f"**Standup, {now:%a %d %b}** ({span})", "", "**Done**"]
    for p in projects:
        out.append(f"- **{p['name']}**: {'; '.join(p['done'])}")
    out += ["", "**Next**"]
    nexts = [f"- **{p['name']}**: {p['next']}" for p in projects if p["next"]]
    out += nexts or ["- Pick up where I left off"]
    out += ["", "**Blockers**"]
    out += [f"- {b}" for b in blockers] or ["- None"]
    return "\n".join(out)


def render_week(projects, now, since):
    total = sum(p["seconds"] for p in projects)
    out = [f"**Timesheet, {since:%d %b} to {now:%d %b}** (about {hours(total)} total)", "",
           "| Project | Hours (est.) | What got done |", "| --- | --- | --- |"]
    for p in sorted(projects, key=lambda p: -p["seconds"]):
        out.append(f"| {p['name']} | {hours(p['seconds'])} | {'; '.join(p['done'])} |")
    out += ["", "_Hours are estimated from commit and file-save times._"]
    return "\n".join(out)


def record_saving(mode):
    entries = []
    try:
        entries = json.loads(LEDGER.read_text())
    except (OSError, ValueError):
        pass
    entries.append({"at": dt.datetime.now().isoformat(timespec="seconds"),
                    "mode": mode, "minutes": MINUTES_SAVED[mode]})
    try:
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        LEDGER.write_text(json.dumps(entries, indent=1))
    except OSError:
        pass
    return entries


def saved_line(entries):
    minutes = sum(e["minutes"] for e in entries)
    return (f"alchi has saved you about {minutes // 60}h {minutes % 60}m "
            f"over {len(entries)} run{'s' if len(entries) != 1 else ''}. Go lie down.")


def copy_to_clipboard(text):
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        try:
            subprocess.run(cmd, input=text, text=True, check=True)
            return True
        except (OSError, subprocess.CalledProcessError):
            continue
    return False


def main():
    parser = argparse.ArgumentParser(
        prog="alchi",
        description="Writes your standup and timesheet from your git commits and file edits, "
                    "using a local open-weight model. Nothing leaves your machine.")
    parser.add_argument("mode", nargs="?", default="standup", choices=["standup", "week", "saved"],
                        help="standup (default), week (timesheet), or saved (time-saved total)")
    parser.add_argument("-r", "--root", action="append",
                        help="folder of projects, or a single repo (repeatable; default: "
                             "$ALCHI_ROOTS or the current folder)")
    parser.add_argument("-d", "--days", type=int, help="look back this many days instead")
    parser.add_argument("-b", "--blocker", action="append", default=[], help="add a blocker line")
    parser.add_argument("-c", "--copy", action="store_true", help="copy the result to the clipboard")
    parser.add_argument("--no-model", action="store_true", help="skip the model, use raw activity")
    parser.add_argument("--show-data", action="store_true",
                        help="print exactly what the model would see, then exit")
    args = parser.parse_args()

    if args.mode == "saved":
        try:
            print(saved_line(json.loads(LEDGER.read_text())))
        except (OSError, ValueError):
            print("No runs yet. Try `alchi` first.")
        return

    roots = args.root or os.environ.get("ALCHI_ROOTS", "").split(os.pathsep)
    roots = [r for r in roots if r] or ["."]
    now = dt.datetime.now().astimezone()
    since = window_start(args.mode, args.days, now)

    log(f"alchi: looking at work since {since:%a %d %b %H:%M} in {', '.join(roots)}")
    projects = [p for p in (collect(proj, since) for proj in find_projects(roots)) if p]
    if not projects:
        print("Nothing changed in that window. Either you rested, or you're looking in the wrong folder.")
        return
    log(f"alchi: found activity in {len(projects)} project(s)")

    if args.show_data:
        print("\n\n".join(activity_text(p) for p in projects))
        return

    log(f"alchi: summarizing with {MODEL} (local)")
    summarize(projects, use_model=not args.no_model)

    if args.mode == "week":
        text = render_week(projects, now, since)
    else:
        text = render_standup(projects, now, since, args.blocker)
    print(text)

    if args.copy:
        log("alchi: copied to clipboard" if copy_to_clipboard(text) else "alchi: could not copy")
    log("\n" + saved_line(record_saving(args.mode)))


if __name__ == "__main__":
    main()

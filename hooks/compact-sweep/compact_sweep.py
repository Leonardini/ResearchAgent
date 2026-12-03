#!/usr/bin/env python3
"""Automatic pre-compact sweep for Claude Code, run by hooks.

A long session's context gets compacted, and compaction is where work goes missing: files
left in the session scratchpad, a detached job still running that nothing records, an
untracked file in the repository. Claude Code does not let a command, a skill or the model
start compaction (docs: skills.md, commands.md), so the sweep runs inside /compact itself,
through three hooks in ~/.claude/settings.json:

  pre    PreCompact (typed and automatic). Lists what a compaction could strand and hands the
         list to the summariser (stdout on exit 0 becomes instructions for the summary): the
         session scratchpad, files changed in /tmp since the last compaction, processes of
         this project still running, the memory-watchdog count, untracked files in the
         project's git repository and the size of the memory index. On a TYPED /compact it
         stops the compaction (exit 2) while a job of this project has been running for
         LONG_JOB_MIN_AGE_S or more with no line in the project's memory notes, on the rule
         that a long-lived job should be recorded before it is launched. '/compact
         skip-sweep' compacts without it.
  post   PostCompact. Saves the summary as a handoff file under ~/.claude/handoffs/<project>/.
  start  SessionStart, matcher 'compact'. Tells the first turn after the compaction what the
         sweep flagged, so the model files it before answering anything else.

"Since the last compaction" means since the transcript's last compaction boundary, or since
its first entry.

macOS. It shells out to ps, lsof, launchctl and git, and reads /private/tmp.
Test knobs, never passed by the hooks: --min-age-s N, --memory-dir DIR.
"""
import argparse
import datetime
import glob
import json
import os
import re
import stat
import subprocess
import sys
import time

# ---- constants register: what each one decides, and why this value ----
LONG_JOB_MIN_AGE_S = 600          # a job running this long is long-lived; a sprint timer or a quick script is not
LIST_CAP = 25                     # entries listed per section; the full count is always given
SUMMARY_INSTR_CAP = 9500          # chars of stdout; Claude Code passes at most 10,000 per hook to the summariser
MEMORY_INDEX_LIMIT_CHARS = int(24.4 * 1024)  # the harness cuts MEMORY.md above 24.4 KB (its own warning, 28 Nov 2026)
MEMORY_INDEX_LINE_CAP = 200       # harness guidance: one index line under ~200 chars
CMD_SHOW = 160                    # chars of a command line shown
TMP_WALK_CAP = 5000               # files visited per /tmp folder; past it the count is reported as a lower bound
STATE_FRESH_S = 3600              # a sweep record older than this is not from the compaction that just ran
SKIP_WORD = "skip-sweep"          # '/compact skip-sweep' compacts without the sweep

HOME = os.path.expanduser("~")
HANDOFF_ROOT = os.path.join(HOME, ".claude", "handoffs")
HANDOFF_WAIT_S = 3.0   # SessionStart and PostCompact fire together after a compaction, in no documented order;
                       # on 29 Nov 04:43 start() wrote its notice before post() had recorded the handoff
HANDOFF_POLL_S = 0.2   # how often start() re-reads the sweep record while it waits
HERE = os.path.dirname(os.path.abspath(__file__))
IGNORE_FILE = os.path.join(HERE, "compact_sweep_ignore.json")
LAUNCH_AGENTS = os.path.join(HOME, "Library", "LaunchAgents")
TMP = "/private/tmp"              # macOS: /tmp links here, and Claude Code keeps its session folders here
JOB_INTERPRETERS = {"python", "Rscript", "R", "julia", "node", "java", "perl", "ruby"}
SHELLS = {"bash", "sh", "zsh"}
WRAPPERS = {"timeout", "nohup", "caffeinate", "nice", "env", "time"}
SCRIPT_EXT = re.compile(r"\.(py|R|r|jl|js|mjs|pl|rb|sh|zsh|bash)$")
GUI_APP = re.compile(r"^/(System|Applications/[^/]+\.app)/")   # app bundles and the OS: never a job you launched


def now():
    return datetime.datetime.now().astimezone()


def parse_ts(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))


def hhmm(t):
    return t.astimezone().strftime("%a %d %b %H:%M")


def dur(seconds):
    m = int(seconds // 60)
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m} min"


def size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def read_input():
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit("compact_sweep: no hook input on stdin")
    return json.loads(raw)


def slug_of(transcript_path):
    return os.path.basename(os.path.dirname(transcript_path))


def state_path(slug, session_id):
    return os.path.join(HANDOFF_ROOT, slug, session_id + ".sweep.json")


def load_state(slug, session_id):
    p = state_path(slug, session_id)
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def write_state(slug, session_id, state):
    p = state_path(slug, session_id)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)   # atomic: start() may be reading the record while post() rewrites it


def window_start(transcript_path):
    """Time of the last compaction boundary in the transcript, else of its first timestamped entry."""
    with open(transcript_path, encoding="utf-8") as f:
        lines = f.readlines()
    first = boundary = None
    for i, line in enumerate(lines):
        try:
            o = json.loads(line)
        except json.JSONDecodeError:
            if i == len(lines) - 1:
                continue        # not promised: the harness may be writing the last line at this moment
            raise
        ts = o.get("timestamp")
        if not ts:
            continue
        if first is None:
            first = parse_ts(ts)
        if o.get("type") == "system" and o.get("subtype") == "compact_boundary":
            boundary = parse_ts(ts)
    if first is None:
        raise SystemExit(f"compact_sweep: no timestamped entry in {transcript_path}")
    return boundary or first


def scratch_files(session_dir):
    sp = os.path.join(session_dir, "scratchpad")
    found = []
    if os.path.isdir(sp):
        for root, _dirs, files in os.walk(sp):
            for fn in files:
                p = os.path.join(root, fn)
                st = os.lstat(p)
                found.append((os.path.relpath(p, sp), st.st_size, st.st_mtime))
    return sp, sorted(found)


def tmp_entries(win, prefixes, uid):
    """Your top-level /tmp entries changed since `win`, minus the ignore list. Folders give a file count."""
    cut = win.timestamp()
    found = []
    for name in sorted(os.listdir(TMP)):
        if any(name.startswith(p) for p in prefixes):
            continue
        p = os.path.join(TMP, name)
        st = os.lstat(p)
        if st.st_uid != uid:
            continue
        if stat.S_ISDIR(st.st_mode):
            changed, visited, capped = 0, 0, False
            for root, _dirs, files in os.walk(p):
                for fn in files:
                    visited += 1
                    if visited > TMP_WALK_CAP:
                        capped = True
                        break
                    try:
                        m = os.lstat(os.path.join(root, fn)).st_mtime
                    except FileNotFoundError:
                        continue    # not promised: another process may delete a file during the walk
                    changed += m >= cut
                if capped:
                    break
            if changed or st.st_mtime >= cut:
                found.append(f"{name}/ ({changed}{'+' if capped else ''} files changed)")
        elif stat.S_ISREG(st.st_mode) and st.st_mtime >= cut:
            found.append(f"{name} ({size(st.st_size)}, {hhmm(datetime.datetime.fromtimestamp(st.st_mtime))})")
    return found


def processes():
    env = dict(os.environ, LC_ALL="C")      # one fixed lstart format: 'Sun Nov  1 10:13:22 2026'
    out = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,uid=,lstart=,command="],
                         capture_output=True, text=True, check=True, env=env).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 8)
        if len(parts) != 9:
            raise SystemExit(f"compact_sweep: unexpected ps line {line!r}")
        start = datetime.datetime.strptime(" ".join(parts[3:8]), "%a %b %d %H:%M:%S %Y").astimezone()
        rows.append({"pid": int(parts[0]), "ppid": int(parts[1]), "uid": int(parts[2]),
                     "start": start, "cmd": parts[8]})
    return rows


def ancestors(rows):
    parent = {r["pid"]: r["ppid"] for r in rows}
    seen, p = set(), os.getpid()
    while p and p not in seen:
        seen.add(p)
        p = parent.get(p, 0)
    return seen


def descendants(rows, roots):
    kids = {}
    for r in rows:
        kids.setdefault(r["ppid"], []).append(r["pid"])
    out, stack = set(), list(roots)
    while stack:
        p = stack.pop()
        if p in out:
            continue
        out.add(p)
        stack.extend(kids.get(p, []))
    return out


WATCHDOG_NAME = r"(?:memguard|memory_watchdog)[\w.-]*"


def is_watchdog(cmd):
    """True when the process is RUNNING a watchdog script, not merely naming one.

    A monitoring loop that calls `pgrep -f tools/memguard.sh` to check the watchdog is still alive
    is a check, not a second watchdog. A plain substring search counts that loop as a watchdog and
    reports two, and a false alarm on every compaction is what trains you to ignore the real one.

    Two ways to qualify, kept deliberately generous so a real second watchdog is not missed:
      (a) the script is one of the first few argv tokens (`bash tools/memguard.sh 31000 30000`);
      (b) its path appears anywhere and the command runs no pgrep/pkill, so it cannot be a liveness check.
    """
    tokens = cmd.split()
    if any(re.search(r"(?:^|/)" + WATCHDOG_NAME + r"$", t) for t in tokens[:4]):
        return True
    return bool(re.search(WATCHDOG_NAME + r"\.(?:sh|py)\b", cmd)) and not re.search(r"\bp(?:grep|kill)\b", cmd)


def top_level(subset):
    """Drop processes forked from a process in the same list with the same command line: a shell script's
    subshells (e.g. a watchdog's polling loop) show up as copies of it for a moment, and are not separate jobs."""
    by_pid = {r["pid"]: r for r in subset}
    return [r for r in subset if not (r["ppid"] in by_pid and by_pid[r["ppid"]]["cmd"] == r["cmd"])]


def own_launch_agent_pids():
    """PIDs of your own launchd agents (~/Library/LaunchAgents): timers and reminders, not jobs to record."""
    labels = {f[:-6] for f in os.listdir(LAUNCH_AGENTS) if f.endswith(".plist")} if os.path.isdir(LAUNCH_AGENTS) else set()
    out = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=True).stdout
    pids = set()
    for line in out.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) == 3 and cols[2] in labels and cols[0].isdigit():
            pids.add(int(cols[0]))
    return pids


def cwd_of(pids):
    if not pids:
        return {}
    # Return code not checked on purpose (not promised): lsof exits 1 when a process ended between ps and lsof.
    out = subprocess.run(["lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, pids)), "-Fpn"],
                         capture_output=True, text=True).stdout
    res, cur = {}, None
    for line in out.splitlines():
        if line.startswith("p"):
            cur = int(line[1:])
        elif line.startswith("n") and cur is not None:
            res[cur] = line[1:]
    return res


def is_claude(cmd):
    first = cmd.split()[0] if cmd.split() else ""
    return os.path.basename(first) == "claude" or "@anthropic-ai/claude-code" in cmd


SNAPSHOT = "/.claude/shell-snapshots/"    # Claude Code runs every Bash command as 'zsh -c source <snapshot> ... eval ...'


def is_interactive_shell(cmd):
    """A terminal's own shell ('-zsh', 'zsh -l'): where you type, not a job."""
    t = cmd.split()
    if not t:
        return True
    exe = os.path.basename(t[0])
    return exe.startswith("-") or (exe in SHELLS and all(x.startswith("-") and x != "-c" for x in t[1:]))


def shown_cmd(cmd):
    """The command as a person would recognise it: for a Claude Code shell, the command inside its eval."""
    if SNAPSHOT in cmd and "eval '" in cmd:
        inner = cmd.split("eval '", 1)[1].replace("'\"'\"'", "'")
        return "[Claude shell] " + inner.split("' < /dev/null", 1)[0]
    return cmd


def owning_claude(pid, parent, claude_pids):
    """The Claude Code process this one descends from, or None if it runs on its own (detached)."""
    seen = set()
    while pid and pid not in seen:
        if pid in claude_pids:
            return pid
        seen.add(pid)
        pid = parent.get(pid, 0)
    return None


def unwrap(tokens):
    """Drop leading wrappers and their options ('nohup', 'caffeinate -i -t 300', 'timeout 3600'): what is left runs."""
    while tokens and os.path.basename(tokens[0]) in WRAPPERS:
        tokens = tokens[1:]
        while tokens and (tokens[0].startswith("-") or "=" in tokens[0] or re.fullmatch(r"[\d.]+[smhd]?", tokens[0])):
            tokens = tokens[1:]
    return tokens


def job_identity(tokens, project):
    """(is_job, script): is this a job someone launched, and the script name a memory note would mention."""
    if any(SNAPSHOT in t for t in tokens):
        return False, None      # a Claude Code command shell; the work it runs shows up as its own processes
    tokens = unwrap(tokens)
    if not tokens:
        return False, None
    exe = os.path.basename(tokens[0])
    # macOS runs framework Pythons as '.../Python.app/Contents/MacOS/Python': match the name case-insensitively
    base = "python" if exe.lower().startswith("python") else exe
    args = [t.split("=", 1)[1] if t.startswith("--file=") else t for t in tokens[1:]]   # R runs scripts as --file=x.R
    scripts = [t for t in args if not t.startswith("-")
               and (SCRIPT_EXT.search(t) or (os.path.isabs(t) and os.path.isfile(t)))]
    script = os.path.basename(scripts[0]) if scripts else None
    if base in JOB_INTERPRETERS:
        return True, script
    if exe in SHELLS:
        return script is not None, script
    if tokens[0].startswith(project + os.sep):
        return True, exe
    return False, script


def memory_text(memory_dir):
    texts = []
    for p in sorted(glob.glob(os.path.join(memory_dir, "*.md"))):
        with open(p, encoding="utf-8") as f:
            texts.append(f.read())
    return "\n".join(texts)


def git_untracked(cwd):
    r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if r.returncode != 0:
        return None, []             # not a git repository: an ordinary case, not an error
    root = r.stdout.strip()
    out = subprocess.run(["git", "-C", root, "status", "--porcelain", "--untracked-files=normal"],
                         capture_output=True, text=True, check=True).stdout
    return root, [l[3:] for l in out.splitlines() if l.startswith("?? ")]


def capped(items, fmt):
    shown = [fmt(x) for x in items[:LIST_CAP]]
    if len(items) > LIST_CAP:
        shown.append(f"  ... and {len(items) - LIST_CAP} more")
    return shown


def pre(inp, args):
    trigger = inp.get("trigger")
    if trigger not in ("manual", "auto"):
        raise SystemExit(f"compact_sweep pre: unexpected trigger {trigger!r}")
    sid, tp, cwd = inp["session_id"], inp["transcript_path"], inp["cwd"].rstrip(os.sep)
    slug, stamp = slug_of(tp), now()
    if SKIP_WORD in (inp.get("custom_instructions") or "").lower():
        write_state(slug, sid, {"ts": stamp.isoformat(timespec="seconds"), "trigger": trigger, "skipped": True})
        print("The automatic pre-compact sweep was skipped ('/compact skip-sweep'). "
              "Say so in one line of the summary.")
        return 0

    uid = os.getuid()
    with open(IGNORE_FILE, encoding="utf-8") as f:
        ignore = json.load(f)
    win = window_start(tp)
    harness_dir = os.path.join(TMP, f"claude-{uid}", slug, sid)
    scratch, sfiles = scratch_files(harness_dir)
    tmp = tmp_entries(win, ignore["tmp_prefixes"], uid)

    rows = processes()
    skip = ancestors(rows) | descendants(rows, own_launch_agent_pids())
    cand = [r for r in rows if r["uid"] == uid and r["pid"] not in skip and r["ppid"] != os.getpid()
            and not is_claude(r["cmd"]) and not GUI_APP.match(r["cmd"]) and unwrap(r["cmd"].split())
            and not is_interactive_shell(r["cmd"])
            and not any(p in r["cmd"] for p in ignore["process_patterns"])]
    cwds = cwd_of([r["pid"] for r in cand])
    mine = top_level([r for r in cand if cwds.get(r["pid"], "") == cwd or cwds.get(r["pid"], "").startswith(cwd + os.sep)
                      or cwd + os.sep in r["cmd"] or scratch in r["cmd"]])
    mem_dir = args.memory_dir or os.path.join(HOME, ".claude", "projects", slug, "memory")
    mem = memory_text(mem_dir)
    min_age = LONG_JOB_MIN_AGE_S if args.min_age_s is None else args.min_age_s
    parent = {r["pid"]: r["ppid"] for r in rows}
    claude_pids = {r["pid"] for r in rows if is_claude(r["cmd"])}
    procs, hazard_rows = [], []
    for r in sorted(mine, key=lambda r: r["pid"]):
        age = (stamp - r["start"]).total_seconds()
        is_job, script = job_identity(r["cmd"].split(), cwd)
        rec = bool(re.search(rf"\b{r['pid']}\b", mem)) or bool(script and script in mem)
        owner = owning_claude(r["pid"], parent, claude_pids)
        # Only a DETACHED job outlives its session. A process under a
        # live Claude session is that session's own work: listed for the summary, never a reason to stop /compact.
        where = f"under Claude session pid {owner}" if owner else ("recorded in memory" if rec else "detached, NOT in memory")
        procs.append(f"pid {r['pid']}, running {dur(age)}, {where}: {shown_cmd(r['cmd'])[:CMD_SHOW]}")
        if is_job and owner is None and age >= min_age and not rec:
            hazard_rows.append(r)
    flagged = {r["pid"] for r in hazard_rows}
    hazards = [f"pid {r['pid']}, running {dur((stamp - r['start']).total_seconds())}, detached, no line in memory: "
               f"{shown_cmd(r['cmd'])[:CMD_SHOW]}" for r in hazard_rows if r["ppid"] not in flagged]
    watchdogs = top_level([r for r in rows if r["uid"] == uid and r["pid"] not in skip
                           and is_watchdog(r["cmd"])])
    repo, untracked = git_untracked(cwd)
    mem_index = os.path.join(mem_dir, "MEMORY.md")

    out = ["--- sweep ---", f"Since the last compaction: {hhmm(win)}. Project folder: {cwd}"]
    out.append(f"Scratchpad ({scratch}): {len(sfiles)} files" + ("" if os.path.isdir(harness_dir) else
               " [the session's temp folder was not found: Claude Code may have moved it, so check by hand]"))
    out += capped(sfiles, lambda x: f"  - {x[0]} ({size(x[1])}, {hhmm(datetime.datetime.fromtimestamp(x[2]))})")
    out.append(f"/tmp entries of yours changed since then (ignore list applied): {len(tmp)}")
    out += capped(tmp, lambda x: "  - " + x)
    out.append(f"Processes of this project still running: {len(procs)}")
    out += capped(procs, lambda x: "  - " + x)
    out.append(f"Memory watchdogs running: {len(watchdogs)}" + (" (more than one is usually a mistake)" if len(watchdogs) > 1 else ""))
    if repo:
        out.append(f"Git repository {repo}: {len(untracked)} untracked files")
        out += capped(untracked, lambda x: "  - " + x)
    if os.path.isfile(mem_index):
        with open(mem_index, encoding="utf-8") as f:
            t = f.read()
        longest = max(len(l) for l in t.split("\n"))
        over = len(t) > MEMORY_INDEX_LIMIT_CHARS
        out.append(f"Memory index: {len(t)} of {MEMORY_INDEX_LIMIT_CHARS} chars ({'OVER: lines past the limit are not loaded' if over else 'within the limit'}); "
                   f"longest line {longest} chars" + (" (over the ~200 guidance)" if longest > MEMORY_INDEX_LINE_CAP else ""))
    for h in hazards:
        out.append("HAZARD (stops a typed /compact): " + h)
    out.append("--- end sweep ---")

    todo = []
    if sfiles:
        todo.append(f"{len(sfiles)} files in the scratchpad ({scratch})")
    if tmp:
        todo.append(f"{len(tmp)} /tmp entries changed since {hhmm(win)}")
    todo += ["long-running job with no memory line: " + h for h in hazards]
    if len(watchdogs) > 1:
        todo.append(f"{len(watchdogs)} memory watchdogs running (more than one is usually a mistake)")
    write_state(slug, sid, {"ts": stamp.isoformat(timespec="seconds"), "trigger": trigger, "window_start": win.isoformat(),
                            "todo": todo, "hazards": hazards, "sweep": out})

    if hazards and trigger == "manual":
        sys.stderr.write("The pre-compact sweep stopped this /compact:\n" + "\n".join("- " + h for h in hazards) +
                         "\nRecord each job in your memory notes (what it is, what it waits on, cores and RAM, where its "
                         "output goes, how to stop it), then run /compact again. To compact anyway: /compact skip-sweep\n")
        return 2

    head = ["AUTOMATIC PRE-COMPACT SWEEP (hook, " + hhmm(stamp) + f", trigger: {trigger}).",
            "Instructions for this summary: copy the sweep block below verbatim under the heading 'Pre-compact sweep'.",
            "Then, from the conversation, mark each scratchpad or /tmp item PRODUCTION (name the project folder it",
            "belongs in) or DISPOSABLE, and say for each process whether it is expected to keep running.",
            "Then write a section 'Handoff': what was done since the last compaction; what is open (questions and",
            "proposals awaiting the user, in their words where possible); what is next, by day. Include anything",
            "said in passing that has not yet been written down."]
    text = "\n".join(head + out)
    if len(text) > SUMMARY_INSTR_CAP:
        text = text[:SUMMARY_INSTR_CAP] + "\n[sweep cut at the hook's output limit; full list in " + state_path(slug, sid) + "]"
    print(text)
    return 0


def handoff_folder(cwd, slug):
    """Where post() saves the handoff and where start() says to look. Point this at a folder
    inside the project if you would rather keep handoffs beside the code."""
    return os.path.join(HANDOFF_ROOT, slug)


def post(inp, args):
    summary = inp.get("compact_summary")
    if not summary:
        raise SystemExit("compact_sweep post: the PostCompact input has no compact_summary")
    trigger = inp.get("trigger", "unknown")
    sid, tp, cwd = inp["session_id"], inp["transcript_path"], inp["cwd"].rstrip(os.sep)
    slug, stamp = slug_of(tp), now()
    folder = handoff_folder(cwd, slug)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, stamp.strftime("%Y-%m-%d-%H%M%S") + f"-compact-{trigger}.md")
    if os.path.exists(path):
        raise SystemExit(f"compact_sweep post: {path} already exists")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# Compaction handoff, {stamp:%a %d %b %Y %H:%M} ({trigger})\n\n"
                f"_Saved by the PostCompact hook (~/.claude/hooks/compact_sweep.py); session {sid}._\n\n{summary}\n")
    state = load_state(slug, sid) or {}
    state["handoff_file"] = path
    write_state(slug, sid, state)
    return 0


def start(inp, args):
    if inp.get("source") != "compact":
        raise SystemExit(f"compact_sweep start: expected source 'compact', got {inp.get('source')!r}")
    slug, sid = slug_of(inp["transcript_path"]), inp["session_id"]
    state = load_state(slug, sid)
    if state is None:
        print("Compaction just ran, and no pre-compact sweep record exists for it (the sweep hook did not run).")
        return 0
    age = (now() - parse_ts(state["ts"])).total_seconds()
    if age > STATE_FRESH_S:
        print(f"Compaction just ran, but the latest pre-compact sweep record is from {hhmm(parse_ts(state['ts']))}, "
              "not from this compaction.")
        return 0
    if state.get("skipped"):
        print("Compaction just ran with the pre-compact sweep skipped ('/compact skip-sweep').")
        return 0
    hand = state.get("handoff_file")
    give_up = time.monotonic() + HANDOFF_WAIT_S
    while hand is None and time.monotonic() < give_up:
        # Not promised: the PostCompact hook may still be writing the handoff, since the two hooks start
        # together. Waiting, then saying where it will be, is the design here, not a fallback.
        time.sleep(HANDOFF_POLL_S)
        hand = load_state(slug, sid).get("handoff_file")
    if hand is None:
        hand = ("not recorded yet when this notice was written (the PostCompact hook runs alongside it); "
                f"the newest *-compact-*.md in {handoff_folder(inp['cwd'], slug)} is this compaction's")
    if not state["todo"]:
        print(f"Compaction just ran; the pre-compact sweep found nothing to file. Handoff saved: {hand}")
        return 0
    print("Compaction just ran. The automatic pre-compact sweep flagged:\n" +
          "\n".join("- " + t for t in state["todo"]) +
          "\nThe summary's 'Pre-compact sweep' section marks each item production or disposable. Before answering "
          "the next message: move production files into their project folder (git add them where it is a "
          "repository), leave disposable ones alone (delete nothing), add a memory line for any detached job not "
          "yet recorded, finish any open capture review, then say in one line what you moved.\n"
          f"Handoff saved: {hand}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=["pre", "post", "start"])
    ap.add_argument("--min-age-s", type=int, default=None, help="test knob: long-job age threshold in seconds")
    ap.add_argument("--memory-dir", default=None, help="test knob: memory notes folder to check jobs against")
    args = ap.parse_args()
    sys.exit({"pre": pre, "post": post, "start": start}[args.mode](read_input(), args))


if __name__ == "__main__":
    main()

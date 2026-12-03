# Automatic pre-compact sweep for Claude Code

A long Claude Code session eventually compacts, and compaction is where work goes missing.
Files sit in the session scratchpad and are never filed. A detached job keeps running that
nothing records, so the next session cannot see it in the transcript — it was never in the
transcript. An untracked file never gets added. None of this is visible after the fact,
because the context that knew about it is gone.

These three hooks run a sweep inside `/compact` itself, list what the compaction could
strand, and hand that list to the summariser so it survives into the next context.

Written for macOS; it shells out to `ps`, `lsof`, `launchctl` and `git`, and reads
`/private/tmp`.

## What each hook does

| Hook | When | What it does |
|---|---|---|
| `pre` | `PreCompact`, typed and automatic | Lists the session scratchpad, `/tmp` files changed since the last compaction, this project's still-running processes, the memory-watchdog count, untracked files in the repository, and the size of the memory index. Prints the list plus instructions; on exit 0 Claude Code passes the hook's stdout to the summariser. |
| `post` | `PostCompact` | Saves the finished summary as a dated handoff file under `~/.claude/handoffs/<project>/`. |
| `start` | `SessionStart`, matcher `compact` | Tells the first turn after the compaction what the sweep flagged, so the model files it before answering anything else. |

The reason it lives in hooks at all: Claude Code does not let a command, a skill or the
model start compaction, so "sweep, then compact" cannot be one slash command. It has to run
from inside `/compact`.

## The one part that blocks

On a **typed** `/compact`, `pre` exits 2 and stops the compaction when a job of this project
has been running for ten minutes or more, is detached (not a child of a live Claude Code
process), and has no line in the project's memory notes. The rule behind it is that a job
outliving the session should be recorded before it is launched — what it is, what it waits
on, its cores and memory, where its output goes, and how to stop it. A compaction is the
last moment that record can still be written from context.

`/compact skip-sweep` compacts without any of this.

A process running **under** a live Claude Code session is that session's own work. It is
listed for the summary and is never a reason to block: an early version blocked on a
session's own wait loop, which is a good way to make the check hated.

## Install

1. Copy `compact_sweep.py` and `compact_sweep_ignore.json` into `~/.claude/hooks/`
   (both in the same folder — the script reads the ignore file from beside itself).
2. Add this to the `hooks` object in `~/.claude/settings.json`, merging with whatever is
   already there rather than replacing it:

```json
{
  "hooks": {
    "PreCompact": [
      {
        "matcher": "manual",
        "hooks": [{
          "type": "command",
          "command": "/usr/bin/python3 $HOME/.claude/hooks/compact_sweep.py pre",
          "timeout": 60,
          "onFailure": "block",
          "statusMessage": "Pre-compact sweep"
        }]
      },
      {
        "matcher": "auto",
        "hooks": [{
          "type": "command",
          "command": "/usr/bin/python3 $HOME/.claude/hooks/compact_sweep.py pre",
          "timeout": 60,
          "onFailure": "continue",
          "statusMessage": "Pre-compact sweep"
        }]
      }
    ],
    "PostCompact": [
      {
        "hooks": [{
          "type": "command",
          "command": "/usr/bin/python3 $HOME/.claude/hooks/compact_sweep.py post",
          "timeout": 30,
          "statusMessage": "Saving the compaction handoff"
        }]
      }
    ],
    "SessionStart": [
      {
        "matcher": "compact",
        "hooks": [{
          "type": "command",
          "command": "/usr/bin/python3 $HOME/.claude/hooks/compact_sweep.py start",
          "timeout": 30
        }]
      }
    ]
  }
}
```

The two `PreCompact` entries differ only in `onFailure`. A typed `/compact` is yours to
stop; an automatic one fires because the context is full, so blocking it would leave the
session stuck. That one reports and continues.

While you are trying it out, set `onFailure` to `continue` on both. `block` means that a
sweep which fails for any reason, a missing `python3` included, stops your compaction.

3. Open `/hooks` once, or restart, so the settings are reloaded.

### Checking it works without compacting

Each mode reads hook JSON on stdin, so you can drive it by hand:

```sh
echo '{"trigger":"manual","session_id":"s1","transcript_path":"/path/to/transcript.jsonl","cwd":"'$PWD'"}' \
  | /usr/bin/python3 ~/.claude/hooks/compact_sweep.py pre
```

`--min-age-s N` and `--memory-dir DIR` are test knobs for the blocking rule; the hooks never
pass them.

## Tuning

`compact_sweep_ignore.json` holds what the sweep never reports: `tmp_prefixes` for names in
`/private/tmp` belonging to the system or to Claude Code itself, and `process_patterns` for
long-running infrastructure of your own, such as MCP servers. Add to those lists. Do not
narrow the scan instead — a sweep that stops looking is worse than no sweep, because it
still reads as an all-clear.

The constants at the top of the script each say what they decide and why they hold that
value. The ones worth knowing:

- `LONG_JOB_MIN_AGE_S = 600` — how long a job must have run to count as long-lived.
- `SUMMARY_INSTR_CAP = 9500` — Claude Code passes at most 10,000 characters per hook to the
  summariser; past the cap the sweep points at its own record file instead.
- `MEMORY_INDEX_LIMIT_CHARS` — the size above which a memory index stops being loaded in
  full. Check the current figure against your own harness rather than trusting this one.

## Things learned the hard way

- `PostCompact` and `SessionStart` fire together after a compaction, in no documented order,
  so `start` can run before `post` has saved the handoff. It waits briefly, then says where
  the file will be rather than claiming it does not exist.
- A process that merely *names* a watchdog (`pgrep -f memguard.sh`, a liveness check) is not
  a second watchdog. A plain substring match counts it as one, and a false alarm on every
  compaction trains you to ignore the real one.
- Claude Code runs each Bash command as `zsh -c source <snapshot> … eval …`, so the raw
  `ps` line is unreadable. The sweep shows the command inside the `eval`.
- `lsof` exits non-zero when a process ends between the `ps` call and the `lsof` call. That
  one return code is deliberately not checked; everything else that fails is raised.

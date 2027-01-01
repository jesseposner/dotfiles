# claude-sessions: persist Claude Code, Codex CLI, and Antigravity CLI (`agy`) sessions across reboots

Layered on top of tmux-resurrect + tmux-continuum, which persist the
window/pane/layout/cwd tree. This adds the one thing resurrect cannot:
re-attaching each restored pane to its **exact agent conversation**.

The script and state directory keep their original `claude-sessions` name for
backward compatibility, while manifests now cover Claude Code (both default
`~/.claude` and secondary `CLAUDE_CONFIG_DIR` profiles such as
`~/.claude-personal`), Codex CLI, and Antigravity CLI (`agy`).

## Recovery after a reboot

Nothing comes back by itself (`@continuum-restore 'off'`), so a reboot never
starts dozens of agents at once.

- **With Arche (optional macOS UI):** open `~/src/arche/app/build/Arche.app` before
  starting tmux. It shows the last save, lets you choose what to wake, keep
  asleep or put away, and builds it when you press **Bring to life**.
- **Without Arche:** run `tmux`, then press `prefix + C-r`. Resurrect rebuilds
  the window/pane/layout/cwd tree, and the post-restore hook puts each agent's
  conversation back in its pane, asleep. Press Enter in a pane to wake it.

**Verify it worked:** `python3 ~/.config/tmux/claude-sessions.py status` or
`tail -20 ~/.config/tmux/claude-sessions/hook.log` — look for a recent
timestamped line like
`[restore:sleep] staged asleep N (R resumable: C Claude, D Codex, A agy; ...)`.

**Fallbacks, in escalating order:**

- Layout came back but agent panes are bare shells (hook did not fire) -> run
  it by hand:
  `python3 ~/.config/tmux/claude-sessions.py restore --mode sleep`
- Total fallback -> inspect the plain-JSON manifest, which records each pane's
  agent, session/conversation id, `config_dir` (when non-default), title, and
  cwd:
  `cat ~/.config/tmux/claude-sessions/latest.json`

**Before a planned reboot:** hit `prefix + S`. This runs a full resurrect save;
the post-save hook snapshots the matching Claude, Codex, and `agy` session ids.

Note: tmux does not auto-start at login unless `@continuum-boot 'on'` is set
(it is not by default) — you start tmux yourself.

## How it works

- `claude-sessions.py snapshot` detects every tmux pane running Claude Code,
  Codex, or `agy`, resolves its exact session/conversation id, and writes
  `claude-sessions/latest.json` plus timestamped history (everything newer
  than 7 days is kept, floor of 30 — the manifest that matters is the one
  written just before a disaster, and the loss may not be noticed for days).
- On macOS, a 15-minute LaunchAgent (e.g. `com.local.tmux-save`, running
  `~/.config/tmux/tmux-periodic-save.sh`) triggers `resurrect/scripts/save.sh
  quiet` directly whenever tmux is running, independent of `status-right`
  theme reloads or `tmux-continuum`'s client-count heuristics. It explicitly
  exports `LANG`/`LC_CTYPE=en_US.UTF-8` (tmux 3.8a otherwise sanitizes tab
  delimiters to `_` under `launchd`'s C locale), and `.tmux.conf` sets
  `@resurrect-save-command-strategy 'pgrep'` on macOS (~100x faster than `ps`
  at 100+ panes). `onedark-theme.tmux` also preserves any existing continuum
  save interpolation for Linux/EC2 hosts.
- The manifest also captures every window's name, layout string, and
  automatic-rename setting (one atomic `list-windows` call). Capture only —
  resurrect remains the restore machinery — but it makes the manifest
  self-sufficient: if every resurrect save is corrupt, the full workspace
  shape is still in one JSON file and can be replayed with plain tmux
  commands.
- `restore` pins the manifest it acted on to `claude-sessions/restored-from.json`
  before launching anything. Later snapshots overwrite `latest.json` with the
  post-restore workspace; the pin preserves the boot-time truth. It also
  audits itself: recorded panes with no home in the restored layout are
  counted, and a nonzero count logs a `[restore] WARNING` naming the pinned
  manifest and the rerun command.
- `claude-sessions.py restore` waits briefly for freshly booted shells to
  finish rc initialization (`AGENT_SHELL_WAIT_SECONDS`, default 8s shared
  budget), then injects:
  - Claude Code: `claude --resume <id>` (prefixed with
    `env CLAUDE_CONFIG_DIR=<dir>` when the pane ran under a non-default profile
    like `~/.claude-personal`)
  - Codex CLI: `codex resume <id>`
  - Antigravity CLI: `agy --conversation=<id>`
- If a recorded transcript/conversation no longer exists on disk (or in
  Codex's `state_5.sqlite`), restore starts that agent fresh (preserving
  `CLAUDE_CONFIG_DIR` for personal Claude panes) rather than handing it a dead
  resume id.
- Claude Code >= 2.1.226 shows an interactive "resume from summary or full?"
  menu when resuming an old or large session; a restored pane blocks there
  until answered. After launching, restore watches exactly the Claude panes it
  resumed and confirms the menu on each as it appears (dropping panes early
  once they reach Claude's ready prompt, and capping wait at
  `AGENT_PROMPT_TIMEOUT`, default 180s). `AGENT_RESUME_CHOICE` picks the
  answer: `summary` (default), `full`, or `off` to disable the watcher.
- `claude-sessions.py status [--max-age-minutes 60]` checks resurrect health,
  save/manifest freshness, live resolution coverage, and recent (7d) warnings
  from `hook.log`. Exits non-zero when tmux is running and saves are stale or
  degraded.
- `claude-sessions.py answer-prompts` is the same menu sweep as a manual
  command:
  `answer-prompts [--choice summary|full] [--timeout N] [--targets %1,%2]`.
- Version-1 Claude-only manifests remain restorable; a record without an
  `agent` field is treated as Claude.

### Save integrity guard

resurrect's dumps run as forked subprocesses; on a constrained machine their
output truncates silently while the save still advances the `last` symlink —
burying the newest good save under corrupt ones precisely when nobody is
watching (observed 2026-08-06 during clamshell dark wakes).

Since snapshot runs in lockstep with every resurrect save, it validates the
save it just paired with, two ways:

- **Structural**: sections are dumped panes -> windows -> state, so a
  complete save ends with its state line; an empty file or missing tail means
  the dump was cut off mid-write. Also catches a missing or broken `last`
  symlink.
- **Cross-check**: snapshot independently counts live agent panes from `ps`;
  a fresh save claiming fewer total panes than there are live agent panes is
  lying even if structurally complete. (Applied only to saves written within
  the last two minutes — older saves are allowed to predate workspace
  growth.)

On structural failure, the guard **repoints `last` to the newest structurally
healthy save**, so the post-reboot restore ignores the corrupt data with no
one at the keyboard; degraded files stay on disk for forensics. On a
cross-check failure it warns without repointing. Either way it logs a
timestamped `[save-check] WARNING` to `hook.log` and flashes a 15-second tmux
status message. `/orient` runs `claude-sessions.py status` at session start so
both corrupt saves *and* stalled savers surface immediately.

`AGENT_RESURRECT_DIR` overrides the directory for testing; otherwise
`@resurrect-dir`, `~/.tmux/resurrect`, and the XDG default are tried in
resurrect's own order.

### Exact session-id detection (no heuristics)

All three agents match tmux panes by live process TTY (so `fish -C ...`
wrapped panes are still detected even when tmux reports `pane_current_command=fish`):

**Claude Code:** Reads `<config_dir>/sessions/<pid>.json` across `~/.claude`
and any `~/.claude-*` directories (such as `~/.claude-personal`). Each file
records the exact `pid`, `sessionId`, and `cwd`, and its parent directory
identifies `CLAUDE_CONFIG_DIR`. Fallbacks: `CLAUDE_CODE_SESSION_ID` climbed
from child environments, then `--resume <uuid>` argv.

**Antigravity CLI (`agy`):** Matches live interactive `agy` and `antigravity`
processes and runs one batched `lsof` call to read each process's open
`~/.gemini/antigravity-cli/presence/<uuid>.lock` file — an exact 1-to-1
mapping that works for both idle and active panes and tracks `/resume` or
`/new` switches in place. Titles are enriched from
`~/.gemini/antigravity-cli/conversation_summaries.db`. Fallbacks:
`--conversation`/`--resume`/`-r` argv, then `ANTIGRAVITY_CONVERSATION_ID`
from child environments.

**Codex CLI:** With `[features] daemon_auto_start = false` in
`~/.codex/config.toml`, each Codex pane runs its own process so both the
`SessionStart` hook (`TMUX_PANE` + `master_pid`) and per-process `lsof`
(open `rollout-*.jsonl` or `thread-writer-locks/<uuid>.lock`) resolve every
pane 100% exactly. When connected to a shared `codex app-server
--managed-daemon`:
- `codex-hook` detects daemon ancestry and refuses to overwrite another pane's
  registry entry.
- `detect_codex` falls back to `codex resume <uuid>` argv, then an exact
  1-to-1 CWD bijection against the daemon's live top-level
  `thread-writer-locks` joined to `~/.codex/state_5.sqlite` (leaving
  multi-pane shared-CWD daemon panes `unresolved` rather than guessing).
- Transcript validation checks `state_5.sqlite` as well as both
  `*{id}.jsonl` and compacted `*{id}_*.jsonl` rollouts.

## Wiring

In `~/.tmux.conf`:

- `@resurrect-hook-post-save-all` -> snapshot after every resurrect save
- `@resurrect-hook-post-restore-all` -> resume after resurrect rebuilds layout
- `prefix + S` -> full manual resurrect save; the post-save hook snapshots
  agent ids in lockstep with that exact layout

In your macOS LaunchAgent (e.g. `~/Library/LaunchAgents/com.local.tmux-save.plist`):

- Runs `~/.config/tmux/tmux-periodic-save.sh` every 15 minutes (900s) whenever
  the tmux server is running.

In `~/.codex/hooks.json`:

- `SessionStart` for `startup|resume|clear|compact` ->
  `claude-sessions.py codex-hook`

In `~/.claude/settings.json` and `~/.claude-personal/settings.json`:

- `"cleanupPeriodDays": 365` so transcripts for long-lived panes are not
  purged by Claude's 30-day default.

## Manual use / testing

    python3 ~/.config/tmux/claude-sessions.py list
    python3 ~/.config/tmux/claude-sessions.py status
    python3 ~/.config/tmux/claude-sessions.py snapshot
    python3 ~/.config/tmux/claude-sessions.py restore --dry-run
    python3 ~/.config/tmux/claude-sessions.py answer-prompts --timeout 30
    AGENT_SESSIONS_MANIFEST=/tmp/x.json python3 ~/.config/tmux/claude-sessions.py restore --dry-run
    AGENT_RESTORE_STAGGER=0.4 python3 ~/.config/tmux/claude-sessions.py restore

For isolated tests, set `AGENT_SESSIONS_STATE_DIR=/tmp/agent-sessions`; this
redirects the manifest history and Codex registry as well as `latest.json`.
The older `CLAUDE_SESSIONS_MANIFEST` and `CLAUDE_RESTORE_STAGGER` overrides are
still accepted.

## Notes / gotchas

- Tmux hooks prepend `/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin` to
  `PATH` so `python3` resolves cleanly even if Homebrew's Python symlink
  moves during upgrades (the script stays Python 3.9+ stdlib-compatible).
- Log: `~/.config/tmux/claude-sessions/hook.log` (append-only, timestamped).
- Codex registry: `~/.config/tmux/claude-sessions/codex-registry.json` (bounded
  to the 200 most recently updated pane ids).
- Restore never clobbers a pane already running an agent or editor.
- Restore deliberately does **not** title-match: a stale tmux pane title could
  resume the wrong conversation, which is worse than starting fresh.

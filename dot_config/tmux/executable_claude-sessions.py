#!/usr/bin/env python3
"""
claude-sessions.py: persist & restore Claude Code, Codex CLI, and Antigravity
CLI (agy) sessions across reboots.

Sits on top of tmux-resurrect / tmux-continuum (which persist the
window/pane/layout/cwd tree). This layer adds the one thing resurrect cannot:
re-attaching each restored pane to its exact agent conversation.

Subcommands
  snapshot       : detect every tmux pane running Claude Code, Codex, or agy,
                   resolve its exact session/conversation id, and write a
                   manifest. Wire to resurrect's @resurrect-hook-post-save-all
                   hook so it runs in lockstep with every resurrect save.
  restore        : read the latest manifest and, for each saved agent pane that
                   came back as a bare shell, inject the appropriate resume
                   command. Wire to @resurrect-hook-post-restore-all so it runs
                   after resurrect rebuilds the layout. Launches are staggered
                   to avoid a thundering herd of transcript loads.
  list           : print the current live detection (for testing / sanity).
  status         : check save freshness, resurrect structural health, live
                   resolution coverage, and recent hook warnings. Exits non-zero
                   when tmux is running and saves are stale or unhealthy.
  codex-hook     : consume a Codex SessionStart hook payload from stdin and
                   record its exact session_id against the inherited TMUX_PANE.
  answer-prompts : manually sweep live Claude panes for the resume-mode menu.

Exact session detection (no mtime/title guessing):
  Claude Code : reads <config_dir>/sessions/<pid>.json across ~/.claude and
                ~/.claude-* (preserving CLAUDE_CONFIG_DIR on restore), with
                CLAUDE_CODE_SESSION_ID child-env and --resume argv fallbacks.
  Antigravity : inspects each live agy/antigravity master via a single batched
                lsof call for ~/.gemini/antigravity-cli/presence/<uuid>.lock,
                with --conversation/--resume argv and child-env fallbacks.
  Codex CLI   : uses the SessionStart hook registry (ignoring shared app-server
                daemon invocations that lack per-pane TMUX_PANE), per-process
                lsof (rollout files and thread-writer-locks), explicit
                `codex resume <uuid>` argv, and an exact 1-to-1 CWD bijection
                against the shared app-server daemon's live top-level locks.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone

# tmux 3.8a sanitizes tab delimiters in format output to '_' under POSIX/C
# locale (for example under launchd); ensure a UTF-8 locale for subprocesses.
if not any(os.environ.get(k) for k in ("LC_ALL", "LC_CTYPE", "LANG")):
    os.environ["LC_CTYPE"] = "en_US.UTF-8"

TMUX = (
    shutil.which("tmux")
    or ("/opt/homebrew/bin/tmux" if os.path.exists("/opt/homebrew/bin/tmux") else "/usr/bin/tmux")
)
LSOF = (
    shutil.which("lsof")
    or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "/usr/bin/lsof")
)
HOME = os.path.expanduser("~")
STATE_DIR = os.environ.get(
    "AGENT_SESSIONS_STATE_DIR",
    os.path.join(HOME, ".config", "tmux", "claude-sessions"),
)
# Preserve the original override while offering a provider-neutral name.
LATEST = os.environ.get(
    "AGENT_SESSIONS_MANIFEST",
    os.environ.get("CLAUDE_SESSIONS_MANIFEST", os.path.join(STATE_DIR, "latest.json")),
)
HOOK_LOG = os.path.join(STATE_DIR, "hook.log")
ARCHE_BRIEFS_PATH = os.environ.get(
    "ARCHE_BRIEFS_PATH",
    os.path.join(HOME, "Library", "Application Support", "Arche", "briefs.json"),
)
ARCHE_RESCUE_DIR = os.environ.get(
    "ARCHE_RESCUE_DIR",
    os.path.join(HOME, "src", "arche", "rescue"),
)
CLAUDE_DEFAULT_CONFIG_DIR = os.path.join(HOME, ".claude")
CLAUDE_PROJECTS = os.path.join(CLAUDE_DEFAULT_CONFIG_DIR, "projects")
CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
CODEX_SESSIONS = os.path.join(CODEX_HOME, "sessions")
CODEX_LOCKS = os.path.join(CODEX_HOME, "thread-writer-locks")
CODEX_STATE_DB = os.path.join(CODEX_HOME, "state_5.sqlite")
CODEX_REGISTRY = os.path.join(STATE_DIR, "codex-registry.json")
# A fresh Codex TUI creates its thread moments after the process starts, and the
# thread id is a uuid7 that embeds its creation time.
CODEX_BIRTH_WINDOW = (-2.0, 30.0)
AGY_HOME = os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or os.path.join(
    HOME, ".gemini", "antigravity-cli"
)
AGY_PRESENCE = os.path.join(AGY_HOME, "presence")
AGY_CONVERSATIONS = os.path.join(AGY_HOME, "conversations")
AGY_SUMMARIES_DB = os.path.join(AGY_HOME, "conversation_summaries.db")
SNAPSHOT_LOCK = os.path.join(STATE_DIR, "snapshot.lock")

AGENTS = ("claude", "codex", "agy")
KEEP_HISTORY = 30  # floor: never keep fewer than this many manifests
KEEP_DAYS = 7  # retain all manifests newer than this, regardless of count
KEEP_CODEX_REGISTRY = 200  # stale tmux pane ids are harmless, but bound the file
SETTLE_SECONDS = float(os.environ.get("AGENT_RESTORE_SETTLE", "1.0"))
SHELL_WAIT_SECONDS = float(os.environ.get("AGENT_SHELL_WAIT_SECONDS", "8.0"))
STAGGER_SECONDS = float(
    os.environ.get(
        "AGENT_RESTORE_STAGGER",
        os.environ.get("CLAUDE_RESTORE_STAGGER", "0.4"),
    )
)
RESTORE_MODE = os.environ.get("AGENT_RESTORE_MODE", "sleep")
MAX_SAVE_AGE_MINUTES = float(os.environ.get("AGENT_MAX_SAVE_AGE_MINUTES", "60"))

SLEEP_PANE_OPTIONS = (
    "@agent_state",
    "@agent_kind",
    "@agent_session_id",
    "@agent_config_dir",
    "@agent_codex_home",
    "@agent_cwd",
    "@agent_title",
    "@agent_transcript_path",
    "@agent_rescue_path",
)

# Claude Code >= 2.1.226 interposes an interactive "resume from summary or
# full?" menu when resuming an old or large session; a restored pane blocks
# there until answered. "summary" and "full" pick that option; "off" disables
# the watcher entirely.
RESUME_CHOICE = os.environ.get("AGENT_RESUME_CHOICE", "summary")
PROMPT_TIMEOUT = float(os.environ.get("AGENT_PROMPT_TIMEOUT", "180"))
PROMPT_POLL_SECONDS = 3.0
# Both must be on screen before a pane is judged to be sitting at the menu; a
# single marker can appear in ordinary scrollback (for example a pane that
# printed this script's own output).
RESUME_PROMPT_MARKERS = ("Resume from summary", "Enter to confirm")
# Signals that a resumed Claude pane has bypassed the summary/full menu and
# reached its interactive prompt.
CLAUDE_READY_MARKERS = ("? for shortcuts", "shift+tab", "bypass permissions", "auto mode")

UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
UUID_PATTERN = re.compile(rf"^{UUID_RE}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+")  # tmux reports Claude's version as its command
SHELLS = {"fish", "-fish", "bash", "-bash", "zsh", "-zsh", "sh", "-sh", "login"}
INTERACTIVE_BUSY_CMDS = {
    "claude",
    "codex",
    "agy",
    "antigravity",
    "nvim",
    "vim",
    "vi",
    "emacs",
    "ssh",
    "mosh-client",
    "glow",
    "less",
    "man",
    "top",
    "htop",
    "btop",
    "tail",
    "tmux",
}
CODEX_NON_INTERACTIVE_SUBCMDS = {
    "app-server",
    "exec",
    "e",
    "review",
    "login",
    "logout",
    "mcp",
    "plugin",
    "remote-control",
    "app",
    "completion",
    "update",
    "doctor",
    "sandbox",
    "debug",
    "queue",
    "archive",
    "delete",
    "migrate-rollouts",
    "migrate-nfs-db",
    "unarchive",
    "exec-server",
    "features",
    "help",
}
AGY_NON_INTERACTIVE_SUBCMDS = {
    "acp",
    "agent",
    "agents",
    "changelog",
    "conversations",
    "help",
    "install",
    "login",
    "logout",
    "mcp",
    "mic-serve",
    "models",
    "plugin",
    "plugins",
    "remote-control",
    "update",
    "usage",
}


def log(message: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} {message}", flush=True)


def tmux_cmd(*args: str) -> list[str]:
    socket = os.environ.get("AGENT_TMUX_SOCKET") or os.environ.get("ARCHE_TMUX_SOCKET")
    if socket:
        return [TMUX, "-L", socket, *args]
    return [TMUX, *args]


def run(args: list[str]) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True).stdout
    except OSError:
        return ""


def norm_tty(tty: str) -> str:
    """Normalize to the bare device name used by `ps -o tty=` (for example ttys029)."""
    return tty.replace("/dev/", "")


def munge(cwd: str) -> str:
    return cwd.replace("/", "-")


def munge_claude_strict(cwd: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]", "-", cwd)


def norm_path(path: str | None) -> str:
    if not path:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(path))
    except OSError:
        return path


def command_parts(command: str) -> list[str]:
    try:
        return shlex.split(command.strip())
    except ValueError:
        return command.strip().split()


def atomic_json_write(path: str, value: object) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(value, fh, indent=2)
    os.replace(tmp, path)


# One failed read of Codex's database used to leave every Codex pane unresolved
# without a word, so reads are retried and a final failure is reported.
SQLITE_READ_DELAYS = (0.2, 0.5, 1.0)


def read_sqlite(path: str, query: str, values: list[str] | tuple = ()) -> list[tuple]:
    """Rows of a read-only query, or [] if the file is missing or stays unreadable."""
    if not os.path.exists(path):
        return []
    for delay in (*SQLITE_READ_DELAYS, None):
        con = None
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
            return con.execute(query, values).fetchall()
        except sqlite3.Error as error:
            if delay is None or "no such" in str(error):
                print(f"[detect] can't read {path}: {error}", file=sys.stderr)
                return []
            time.sleep(delay)
        finally:
            if con is not None:
                con.close()
    return []


def open_sqlite_ro(path: str) -> sqlite3.Connection | None:
    if not os.path.exists(path):
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None


# --------------------------------------------------------------------------- #
# Live process and tmux inspection
# --------------------------------------------------------------------------- #
def all_procs() -> dict[str, tuple[str, str, str]]:
    """pid -> (ppid, tty, command-line)."""
    procs: dict[str, tuple[str, str, str]] = {}
    for line in run(
        ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "tty=", "-o", "command="]
    ).splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        pid, ppid, tty, command = parts
        procs[pid] = (ppid, norm_tty(tty), command)
    return procs


def has_tty(tty: str) -> bool:
    return bool(tty) and tty not in ("??", "?")


def extract_flag_uuid(parts: list[str], flags: tuple[str, ...]) -> str | None:
    for idx, token in enumerate(parts[1:], start=1):
        for flag in flags:
            if token == flag and idx + 1 < len(parts):
                candidate = parts[idx + 1]
                if UUID_PATTERN.match(candidate):
                    return candidate
            elif token.startswith(flag + "="):
                candidate = token.split("=", 1)[1]
                if UUID_PATTERN.match(candidate):
                    return candidate
    return None


def extract_codex_resume_uuid(parts: list[str]) -> str | None:
    try:
        resume_idx = parts.index("resume", 1)
    except ValueError:
        return None
    for token in parts[resume_idx + 1 :]:
        if UUID_PATTERN.match(token):
            return token
    return None


def cli_masters(
    procs: dict[str, tuple[str, str, str]], program: str
) -> dict[str, dict]:
    """pid -> {pid, tty, argv_id} for top-level interactive agent processes."""
    masters: dict[str, dict] = {}
    for pid, (_ppid, tty, command) in procs.items():
        if not has_tty(tty):
            continue
        parts = command_parts(command)
        if not parts:
            continue
        base = os.path.basename(parts[0])
        argv_id = None
        if program == "claude":
            if base != "claude":
                continue
            if any(flag in parts[1:] for flag in ("-p", "--print")):
                continue
            argv_id = extract_flag_uuid(parts, ("--resume", "-r"))
        elif program == "codex":
            if base != "codex":
                continue
            if len(parts) > 1 and parts[1] in CODEX_NON_INTERACTIVE_SUBCMDS:
                continue
            argv_id = extract_codex_resume_uuid(parts)
        elif program == "agy":
            if base not in ("agy", "antigravity"):
                continue
            if len(parts) > 1 and parts[1] in AGY_NON_INTERACTIVE_SUBCMDS:
                continue
            if any(
                flag in parts[1:]
                for flag in ("-p", "--print", "--prompt")
            ):
                continue
            argv_id = extract_flag_uuid(parts, ("--conversation", "--resume", "-r"))
        else:
            if base != program:
                continue
            argv_id = extract_flag_uuid(parts, ("--resume",))

        masters[pid] = {
            "pid": pid,
            "tty": tty,
            "argv_id": argv_id,
        }
    return masters


def codex_daemon_pids(procs: dict[str, tuple[str, str, str]]) -> set[str]:
    """PIDs of Codex app-server daemon processes."""
    daemons: set[str] = set()
    for pid, (_ppid, _tty, command) in procs.items():
        parts = command_parts(command)
        if len(parts) >= 2 and os.path.basename(parts[0]) == "codex" and parts[1] == "app-server":
            daemons.add(pid)
    return daemons


def find_ancestor_in(
    pid: str,
    procs: dict[str, tuple[str, str, str]],
    targets: dict[str, dict] | set[str],
) -> str | None:
    hops = 0
    while pid in procs and hops < 50:
        if pid in targets:
            return pid
        pid = procs[pid][0]
        hops += 1
    return None


def find_ancestor_master(
    pid: str,
    procs: dict[str, tuple[str, str, str]],
    masters: dict[str, dict],
) -> str | None:
    return find_ancestor_in(pid, procs, masters)


def batch_lsof(pids: list[str]) -> dict[str, list[str]]:
    """Run batched lsof calls and return pid -> list of open path names."""
    if not pids or not os.path.exists(LSOF):
        return {}
    result: dict[str, list[str]] = {}
    chunk_size = 60
    for idx in range(0, len(pids), chunk_size):
        chunk = pids[idx : idx + chunk_size]
        cur_pid: str | None = None
        for line in run([LSOF, "-a", "-p", ",".join(chunk), "-Fn"]).splitlines():
            if line.startswith("p"):
                cur_pid = line[1:]
                result.setdefault(cur_pid, [])
            elif line.startswith("n") and cur_pid is not None:
                result[cur_pid].append(line[1:])
    return result


def scan_process_env(variables: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """Return variable -> {pid: value} across all visible processes in one pass."""
    out: dict[str, dict[str, str]] = {var: {} for var in variables}
    if sys.platform.startswith("linux") and os.path.isdir("/proc"):
        prefixes = {var: f"{var}=".encode() for var in variables}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/environ", "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            items = raw.split(b"\0")
            for var, prefix in prefixes.items():
                for item in items:
                    if item.startswith(prefix):
                        val = item[len(prefix) :].decode("utf-8", errors="ignore")
                        if val:
                            out[var][entry] = val
                        break
        return out

    # BSD ps suppresses the environment when a custom -o format is supplied.
    patterns = {
        var: re.compile(rf"(?:^|\s){re.escape(var)}=([^\s]+)")
        for var in variables
    }
    for line in run(["ps", "eww", "-A"]).splitlines():
        first = line.split(None, 1)
        if not (first and first[0].isdigit()):
            continue
        pid = first[0]
        for var, pattern in patterns.items():
            if var not in line:
                continue
            match = pattern.search(line)
            if match:
                out[var][pid] = match.group(1)
    return out


def env_session_ids(variable: str) -> dict[str, str]:
    """pid -> UUID for processes whose environment carries `variable`."""
    raw = scan_process_env((variable,)).get(variable, {})
    return {pid: val for pid, val in raw.items() if UUID_PATTERN.match(val)}


def tmux_panes() -> list[dict]:
    fields_spec = (
        "session_name",
        "window_index",
        "window_name",
        "pane_index",
        "pane_id",
        "pane_tty",
        "pane_current_path",
        "pane_current_command",
        "pane_title",
        "@agent_state",
        "@agent_kind",
        "@agent_session_id",
        "@agent_config_dir",
        "@agent_codex_home",
        "@agent_cwd",
        "@agent_title",
        "@agent_transcript_path",
        "@agent_rescue_path",
    )
    keys = (
        "session",
        "window_index",
        "window_name",
        "pane_index",
        "pane_id",
        "tty",
        "cwd",
        "command",
        "title",
        "agent_state",
        "agent_kind",
        "agent_session_id",
        "agent_config_dir",
        "agent_codex_home",
        "agent_cwd",
        "agent_title",
        "agent_transcript_path",
        "agent_rescue_path",
    )
    fmt = "\t".join("#{%s}" % field for field in fields_spec)
    panes = []
    for line in run(tmux_cmd("list-panes", "-a", "-F", fmt)).splitlines():
        fields = (line.split("\t") + [""] * len(keys))[: len(keys)]
        panes.append(dict(zip(keys, fields)))
    return panes


def set_pane_sleep_metadata(
    target: str,
    record: dict,
    rescue_path: str | None = None,
    display_title: str | None = None,
) -> None:
    """Persist asleep agent identity on the tmux pane so periodic snapshots keep it."""
    values = {
        "@agent_state": "asleep",
        "@agent_kind": str(record.get("agent") or ""),
        "@agent_session_id": str(record.get("session_id") or ""),
        "@agent_config_dir": str(record.get("config_dir") or ""),
        "@agent_codex_home": str(record.get("codex_home") or ""),
        "@agent_cwd": str(record.get("cwd") or ""),
        "@agent_title": str(record.get("title") or ""),
        "@agent_transcript_path": str(record.get("transcript_path") or ""),
        "@agent_rescue_path": str(rescue_path or record.get("rescue_path") or ""),
    }
    for opt, val in values.items():
        if val:
            subprocess.run(tmux_cmd("set-option", "-pq", "-t", target, opt, val))
        else:
            subprocess.run(tmux_cmd("set-option", "-puq", "-t", target, opt))
    raw_title = (display_title or record.get("title") or record.get("agent") or "agent").strip()
    clean_title = re.sub(r"^[💤⚠✳⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏\s]+", "", raw_title).strip() or raw_title
    prefix = "⚠ " if rescue_path else "💤 "
    subprocess.run(tmux_cmd("select-pane", "-t", target, "-T", f"{prefix}{clean_title[:48]}"))


def clear_pane_sleep_metadata(target: str) -> None:
    for opt in SLEEP_PANE_OPTIONS:
        subprocess.run(tmux_cmd("set-option", "-puq", "-t", target, opt))


def pane_record(
    pane: dict,
    agent: str,
    session_id: str | None,
    method: str,
    transcript_path: str | None = None,
    config_dir: str | None = None,
    cwd: str | None = None,
    title: str | None = None,
    state: str = "awake",
    codex_home: str | None = None,
    rescue_path: str | None = None,
) -> dict:
    record: dict[str, object] = {
        "agent": agent,
        "session": pane["session"],
        "window_index": pane["window_index"],
        "window_name": pane["window_name"],
        "pane_index": pane["pane_index"],
        "pane_id": pane["pane_id"],
        "cwd": cwd or pane["cwd"],
        "title": title if title is not None else pane["title"],
        "session_id": session_id,
        "method": method,
        "state": state,
    }
    if transcript_path:
        record["transcript_path"] = transcript_path
    if config_dir and norm_path(config_dir) != norm_path(CLAUDE_DEFAULT_CONFIG_DIR):
        record["config_dir"] = config_dir
    if codex_home and norm_path(codex_home) != norm_path(CODEX_HOME):
        record["codex_home"] = codex_home
    if rescue_path:
        record["rescue_path"] = rescue_path
    return record


def pick_tty_master(
    masters: dict[str, dict],
    procs: dict[str, tuple[str, str, str]],
    preferred_pids: set[str] | None = None,
) -> dict[str, dict]:
    """Map tty -> master info, preferring outermost / session-backed master."""
    by_tty: dict[str, list[dict]] = {}
    for info in masters.values():
        by_tty.setdefault(info["tty"], []).append(info)
    chosen: dict[str, dict] = {}
    for tty, candidates in by_tty.items():
        if len(candidates) == 1:
            chosen[tty] = candidates[0]
            continue
        # Drop candidates whose parent chain includes another candidate on the same tty.
        cand_pids = {c["pid"] for c in candidates}
        top_level = [
            c
            for c in candidates
            if find_ancestor_in(procs[c["pid"]][0], procs, cand_pids) is None
        ]
        pool = top_level or candidates
        if preferred_pids:
            preferred = [c for c in pool if c["pid"] in preferred_pids]
            if preferred:
                pool = preferred
        chosen[tty] = sorted(pool, key=lambda c: int(c["pid"]))[-1]
    return chosen


# --------------------------------------------------------------------------- #
# Claude detection
# --------------------------------------------------------------------------- #
def discover_claude_config_dirs(extra_dirs: list[str] | None = None) -> list[str]:
    candidates: list[str] = [CLAUDE_DEFAULT_CONFIG_DIR]
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_dir:
        candidates.append(os.path.expanduser(env_dir))
    try:
        for entry in sorted(os.listdir(HOME)):
            if not entry.startswith(".claude-"):
                continue
            full = os.path.join(HOME, entry)
            if os.path.isdir(full) and (
                os.path.isdir(os.path.join(full, "sessions"))
                or os.path.isdir(os.path.join(full, "projects"))
            ):
                candidates.append(full)
    except OSError:
        pass
    for extra in extra_dirs or []:
        if extra:
            candidates.append(os.path.expanduser(extra))

    seen: set[str] = set()
    unique: list[str] = []
    for path in candidates:
        real = norm_path(path)
        if real and real not in seen and os.path.isdir(path):
            seen.add(real)
            unique.append(path)
    return unique


def load_claude_pid_sessions(config_dirs: list[str]) -> dict[str, dict]:
    """Read <config_dir>/sessions/<pid>.json -> pid_str: {session_id, cwd, config_dir}."""
    sessions: dict[str, dict] = {}
    for cfg in config_dirs:
        sdir = os.path.join(cfg, "sessions")
        if not os.path.isdir(sdir):
            continue
        for path in glob.glob(os.path.join(sdir, "*.json")):
            try:
                with open(path) as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            pid = data.get("pid")
            session_id = data.get("sessionId")
            if pid is None or not isinstance(session_id, str) or not UUID_PATTERN.match(session_id):
                continue
            pid_str = str(pid)
            sessions[pid_str] = {
                "session_id": session_id,
                "cwd": data.get("cwd") if isinstance(data.get("cwd"), str) else None,
                "config_dir": cfg,
                "tmux": data.get("tmux") if isinstance(data.get("tmux"), str) else None,
            }
    return sessions


def claude_transcript_path(
    cwd: str, session_id: str | None, config_dir: str | None = None
) -> str | None:
    if not session_id or not UUID_PATTERN.match(session_id):
        return None
    projects_dir = os.path.join(config_dir or CLAUDE_DEFAULT_CONFIG_DIR, "projects")
    if not os.path.isdir(projects_dir):
        return None
    for slug in dict.fromkeys((munge(cwd), munge_claude_strict(cwd))):
        candidate = os.path.join(projects_dir, slug, f"{session_id}.jsonl")
        if os.path.exists(candidate):
            return candidate
    matches = glob.glob(os.path.join(projects_dir, "*", f"{session_id}.jsonl"))
    return matches[0] if matches else None


def claude_tty_session_map(
    procs: dict[str, tuple[str, str, str]],
    masters: dict[str, dict],
    env: dict[str, str],
) -> dict[str, tuple[str, str]]:
    """tty -> (session_id, method). Live env evidence wins over resume argv."""
    tty_sid: dict[str, tuple[str, str]] = {}
    for info in masters.values():
        if info["argv_id"]:
            tty_sid[info["tty"]] = (info["argv_id"], "argv")
    for env_pid, session_id in env.items():
        if not UUID_PATTERN.match(session_id):
            continue
        master_pid = find_ancestor_master(env_pid, procs, masters)
        if master_pid:
            tty_sid[masters[master_pid]["tty"]] = (session_id, "env")
    return tty_sid


def detect_claude(
    panes: list[dict],
    procs: dict[str, tuple[str, str, str]],
    env_cache: dict[str, dict[str, str]] | None = None,
) -> list[dict]:
    masters = cli_masters(procs, "claude")
    env_cfg_map = (env_cache or {}).get("CLAUDE_CONFIG_DIR", {})
    config_dirs = discover_claude_config_dirs(list(env_cfg_map.values()))
    pid_sessions = load_claude_pid_sessions(config_dirs)
    by_tty = pick_tty_master(masters, procs, preferred_pids=set(pid_sessions.keys()))

    # Only scan child-env CLAUDE_CODE_SESSION_ID if any Claude master lacks a session file.
    missing_session_file = any(info["pid"] not in pid_sessions for info in by_tty.values())
    tty_env_sid: dict[str, tuple[str, str]] = {}
    if missing_session_file:
        if env_cache is None:
            env_cache = scan_process_env(("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR"))
            env_cfg_map = env_cache.get("CLAUDE_CONFIG_DIR", {})
            extra_dirs = discover_claude_config_dirs(list(env_cfg_map.values()))
            if len(extra_dirs) > len(config_dirs):
                pid_sessions = load_claude_pid_sessions(extra_dirs)
        tty_env_sid = claude_tty_session_map(
            procs,
            masters,
            env_cache.get("CLAUDE_CODE_SESSION_ID", {}),
        )

    records = []
    for pane in panes:
        tty = norm_tty(pane["tty"])
        master = by_tty.get(tty)
        is_claude_cmd = bool(VERSION_RE.match(pane["command"])) or pane["command"] == "claude"
        if not master and not is_claude_cmd:
            continue

        session_id: str | None = None
        method = "unresolved"
        config_dir: str | None = None
        cwd = pane["cwd"]

        if master:
            info = pid_sessions.get(master["pid"])
            if info:
                session_id = info["session_id"]
                config_dir = info["config_dir"]
                if info.get("cwd") and os.path.isdir(info["cwd"]):
                    cwd = info["cwd"]
                method = "session-file"
            else:
                config_dir = env_cfg_map.get(master["pid"])
                if tty in tty_env_sid:
                    session_id, method = tty_env_sid[tty]
                elif master["argv_id"]:
                    session_id = master["argv_id"]
                    method = "argv"
        elif tty in tty_env_sid:
            session_id, method = tty_env_sid[tty]

        records.append(
            pane_record(
                pane,
                "claude",
                session_id,
                method,
                config_dir=config_dir,
                cwd=cwd,
            )
        )
    return records


# --------------------------------------------------------------------------- #
# Codex detection and SessionStart registry
# --------------------------------------------------------------------------- #
def load_codex_registry() -> dict[str, dict]:
    try:
        with open(CODEX_REGISTRY) as fh:
            value = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    panes = value.get("panes", {}) if isinstance(value, dict) else {}
    return panes if isinstance(panes, dict) else {}


def is_codex_subagent_source(source: object) -> bool:
    if isinstance(source, dict):
        return "subagent" in source
    if isinstance(source, str):
        if source.startswith("{"):
            try:
                parsed = json.loads(source)
                if isinstance(parsed, dict) and "subagent" in parsed:
                    return True
            except json.JSONDecodeError:
                pass
        return '"subagent"' in source
    return False


def codex_state_db(home: str | None = None) -> str:
    if home is None or norm_path(home) == norm_path(CODEX_HOME):
        return CODEX_STATE_DB
    return os.path.join(home, "state_5.sqlite")


def codex_process_homes(pids: list[str]) -> dict[str, str]:
    """pid -> CODEX_HOME for Codex processes running against a non-default home."""
    if not pids:
        return {}
    env = scan_process_env(("CODEX_HOME",))["CODEX_HOME"]
    return {
        pid: env[pid]
        for pid in pids
        if pid in env and norm_path(env[pid]) != norm_path(CODEX_HOME)
    }


def codex_lock_id(path: str, homes: list[str]) -> str | None:
    """Thread id when `path` is a thread-writer lock in one of `homes`."""
    if not path.endswith(".lock"):
        return None
    parent, name = os.path.split(path)
    if norm_path(parent) not in {
        norm_path(os.path.join(home, "thread-writer-locks")) for home in homes
    }:
        return None
    return name[:-5] if UUID_PATTERN.match(name[:-5]) else None


def load_codex_state_threads(
    thread_ids: set[str] | None = None,
    home: str | None = None,
) -> dict[str, dict]:
    """Read thread metadata from a Codex home's state_5.sqlite (fail-open)."""
    query = "SELECT id, cwd, rollout_path, source, archived FROM threads"
    ids: list[str] = []
    if thread_ids is not None:
        ids = [tid for tid in thread_ids if UUID_PATTERN.match(tid)]
        if not ids:
            return {}
        query += f" WHERE id IN ({','.join('?' for _ in ids)})"
    threads: dict[str, dict] = {}
    for tid, cwd, rollout_path, source, archived in read_sqlite(
        codex_state_db(home), query, ids
    ):
        if isinstance(tid, str):
            threads[tid] = {
                "id": tid,
                "cwd": cwd or "",
                "rollout_path": rollout_path or "",
                "source": source,
                "archived": int(archived or 0),
            }
    return threads


def codex_transcript_path(
    session_id: str | None,
    hint: str | None = None,
    state_threads: dict[str, dict] | None = None,
    home: str | None = None,
) -> str | None:
    if not session_id or not UUID_PATTERN.match(session_id):
        return None
    if hint and os.path.exists(hint):
        return hint
    thread = (
        state_threads.get(session_id)
        if state_threads is not None
        else load_codex_state_threads({session_id}, home).get(session_id)
    )
    if thread:
        rollout = thread.get("rollout_path")
        if rollout and os.path.exists(rollout):
            return rollout
    sessions_dir = (
        CODEX_SESSIONS
        if home is None or norm_path(home) == norm_path(CODEX_HOME)
        else os.path.join(home, "sessions")
    )
    for pattern in (f"*{session_id}.jsonl", f"*{session_id}_*.jsonl"):
        matches = glob.glob(
            os.path.join(sessions_dir, "**", pattern),
            recursive=True,
        )
        if matches:
            return sorted(matches)[-1]
    return None


def codex_session_resumable(
    session_id: str | None,
    hint: str | None = None,
    state_threads: dict[str, dict] | None = None,
    home: str | None = None,
) -> tuple[bool, str | None]:
    """Return (is_resumable, transcript_file_or_None)."""
    if not session_id or not UUID_PATTERN.match(session_id):
        return False, None
    path = codex_transcript_path(session_id, hint, state_threads, home=home)
    if path:
        return True, path
    thread = (
        state_threads.get(session_id)
        if state_threads is not None
        else load_codex_state_threads({session_id}, home).get(session_id)
    )
    if thread and thread.get("archived", 0) == 0:
        return True, None
    return False, None


def read_codex_session_meta(path: str) -> dict | None:
    try:
        with open(path, errors="replace") as fh:
            first = json.loads(fh.readline())
    except (OSError, json.JSONDecodeError):
        return None
    if first.get("type") != "session_meta" or not isinstance(first.get("payload"), dict):
        return None
    payload = first["payload"]
    session_id = payload.get("id")
    if not isinstance(session_id, str) or not UUID_PATTERN.match(session_id):
        return None
    return payload


def codex_lsof_candidates(
    open_paths: list[str],
    state_threads: dict[str, dict],
    home: str = CODEX_HOME,
) -> list[dict]:
    """Return top-level Codex sessions currently held open by a master process."""
    candidates: dict[str, dict] = {}
    default_home = norm_path(home) == norm_path(CODEX_HOME)
    lock_prefix = (
        CODEX_LOCKS if default_home else os.path.join(home, "thread-writer-locks")
    ) + os.sep
    sessions_prefix = (
        CODEX_SESSIONS if default_home else os.path.join(home, "sessions")
    ) + os.sep
    for path in open_paths:
        if (
            path.startswith(sessions_prefix)
            and os.path.basename(path).startswith("rollout-")
            and path.endswith(".jsonl")
        ):
            payload = read_codex_session_meta(path)
            if not payload:
                continue
            if is_codex_subagent_source(payload.get("source")):
                continue
            session_id = payload["id"]
            candidates[session_id] = {
                "session_id": session_id,
                "cwd": payload.get("cwd"),
                "transcript_path": path,
            }
        elif path.startswith(lock_prefix) and path.endswith(".lock"):
            tid = os.path.basename(path)[:-5]
            if not UUID_PATTERN.match(tid) or tid in candidates:
                continue
            thread = state_threads.get(tid)
            if thread:
                if thread.get("archived", 0) != 0 or is_codex_subagent_source(
                    thread.get("source")
                ):
                    continue
                tpath = thread.get("rollout_path")
                candidates[tid] = {
                    "session_id": tid,
                    "cwd": thread.get("cwd"),
                    "transcript_path": tpath if tpath and os.path.exists(tpath) else None,
                }
            else:
                # Fallback when state_5.sqlite isn't present (for example in isolated tests).
                tpath = codex_transcript_path(tid, state_threads={}, home=home)
                if tpath:
                    payload = read_codex_session_meta(tpath)
                    if payload and not is_codex_subagent_source(payload.get("source")):
                        candidates[tid] = {
                            "session_id": tid,
                            "cwd": payload.get("cwd"),
                            "transcript_path": tpath,
                        }
    return list(candidates.values())


def codex_lsof_session(
    open_paths: list[str],
    cwd: str,
    state_threads: dict[str, dict],
    home: str = CODEX_HOME,
) -> dict | None:
    candidates = codex_lsof_candidates(open_paths, state_threads, home)
    target_cwd = norm_path(cwd)
    cwd_matches = [
        candidate
        for candidate in candidates
        if norm_path(candidate.get("cwd")) == target_cwd
    ]
    if len(cwd_matches) == 1:
        return cwd_matches[0]
    if len(candidates) == 1:
        return candidates[0]
    # Multiple top-level sessions are ambiguous; unresolved is safer than wrong.
    return None


def uuid7_seconds(session_id: str) -> float:
    return int(session_id.replace("-", "")[:12], 16) / 1000


def process_start_times(pids: list[str]) -> dict[str, float]:
    """pid -> start time (epoch seconds)."""
    if not pids:
        return {}
    starts: dict[str, float] = {}
    out = run(["env", "LC_ALL=C", "ps", "-o", "pid=,lstart=", "-p", ",".join(pids)])
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        try:
            starts[parts[0]] = time.mktime(
                time.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y")
            )
        except (ValueError, OverflowError):
            continue
    if not starts:
        print("[detect] ps gave no start times for Codex panes", file=sys.stderr)
    return starts


def load_codex_named_threads(home: str | None = None) -> list[dict]:
    """Live top-level threads that carry a name (fail-open on older schemas)."""
    rows = read_sqlite(
        codex_state_db(home),
        "SELECT id, cwd, rollout_path, source, name FROM threads "
        "WHERE archived = 0 AND name IS NOT NULL AND name != ''",
    )
    return [
        {"id": tid, "cwd": cwd or "", "rollout_path": rollout or "", "name": name}
        for tid, cwd, rollout, source, name in rows
        if isinstance(tid, str)
        and UUID_PATTERN.match(tid)
        and not is_codex_subagent_source(source)
    ]


def codex_title_names_thread(pane_title: str, name: str) -> bool:
    """True when a Codex pane title ("<spinner> <name> | <dir>") shows `name`."""
    shown = re.sub(r"^[^\w]+", "", pane_title.rsplit(" | ", 1)[0]).strip()
    wanted = re.sub(r"^[^\w]+", "", name).strip()
    if not shown or not wanted:
        return False
    if shown.endswith("…"):
        stem = shown[:-1].rstrip()
        return len(stem) >= 8 and wanted.startswith(stem)
    return shown == wanted


def codex_birth_session(
    pane: dict, started: float | None, threads: list[dict], claimed: set[str]
) -> dict | None:
    """The thread this pane's process created at startup, if it still shows it.

    Birth time alone would be wrong after /new or /resume inside the TUI, and a
    title alone is often generic ("Respond to greeting"), so both must agree and
    exactly one thread may qualify.
    """
    if started is None:
        return None
    low, high = CODEX_BIRTH_WINDOW
    cwd = norm_path(pane["cwd"])
    matches = [
        thread
        for thread in threads
        if low <= uuid7_seconds(thread["id"]) - started <= high
        and norm_path(thread["cwd"]) == cwd
        and codex_title_names_thread(pane["title"], thread["name"])
    ]
    if len(matches) != 1 or matches[0]["id"] in claimed:
        return None
    return matches[0]


def codex_registry_session(
    pane: dict,
    master: dict,
    registry: dict[str, dict],
    state_threads: dict[str, dict],
) -> dict | None:
    entry = registry.get(pane["pane_id"])
    if not isinstance(entry, dict):
        return None
    session_id = entry.get("session_id")
    if not isinstance(session_id, str) or not UUID_PATTERN.match(session_id):
        return None
    recorded_pid = entry.get("master_pid")
    if recorded_pid is not None and str(recorded_pid) != master["pid"]:
        return None
    if recorded_pid is None and entry.get("cwd") not in (None, pane["cwd"]):
        return None
    resumable, transcript = codex_session_resumable(
        session_id, entry.get("transcript_path"), state_threads
    )
    if not resumable:
        return None
    return {"session_id": session_id, "transcript_path": transcript}


def detect_codex(
    panes: list[dict], procs: dict[str, tuple[str, str, str]]
) -> list[dict]:
    masters = cli_masters(procs, "codex")
    by_tty = pick_tty_master(masters, procs)
    registry = load_codex_registry()
    daemons = codex_daemon_pids(procs)

    # Identify matching panes up front so we can batch lsof once.
    matched_panes: list[tuple[dict, dict | None]] = []
    for pane in panes:
        master = by_tty.get(norm_tty(pane["tty"]))
        if not master and not pane["command"].startswith("codex"):
            continue
        matched_panes.append((pane, master))
    if not matched_panes:
        return []

    master_pids = [m["pid"] for _, m in matched_panes if m is not None]
    lsof_pids = list(dict.fromkeys(master_pids + sorted(daemons)))
    open_by_pid = batch_lsof(lsof_pids)
    home_by_pid = codex_process_homes(master_pids)
    homes = list(dict.fromkeys([CODEX_HOME, *home_by_pid.values()]))

    # Gather all candidate thread IDs so state_5.sqlite is queried at most once.
    candidate_ids: set[str] = set()
    for paths in open_by_pid.values():
        for path in paths:
            tid = codex_lock_id(path, homes)
            if tid:
                candidate_ids.add(tid)
    for pane, master in matched_panes:
        if master and master["argv_id"]:
            candidate_ids.add(master["argv_id"])
        entry = registry.get(pane["pane_id"])
        if isinstance(entry, dict) and isinstance(entry.get("session_id"), str):
            candidate_ids.add(entry["session_id"])
    state_threads: dict[str, dict] = {}
    if candidate_ids:
        for home in homes:
            state_threads.update(load_codex_state_threads(candidate_ids, home))

    records: list[dict] = []
    unresolved_indices: list[int] = []
    claimed_ids: set[str] = set()

    for pane, master in matched_panes:
        session_id: str | None = None
        transcript: str | None = None
        method = "unresolved"
        home = home_by_pid.get(master["pid"], CODEX_HOME) if master else CODEX_HOME

        if master:
            registered = codex_registry_session(pane, master, registry, state_threads)
            if registered:
                session_id = registered["session_id"]
                transcript = registered["transcript_path"]
                method = "hook"
            else:
                opened = codex_lsof_session(
                    open_by_pid.get(master["pid"], []), pane["cwd"], state_threads, home
                )
                if opened:
                    session_id = opened["session_id"]
                    transcript = opened["transcript_path"]
                    method = "lsof"
                elif master["argv_id"]:
                    session_id = master["argv_id"]
                    transcript = codex_transcript_path(
                        session_id, state_threads=state_threads, home=home
                    )
                    method = "argv"

        if session_id:
            claimed_ids.add(session_id)
        else:
            unresolved_indices.append(len(records))
        record = pane_record(pane, "codex", session_id, method, transcript)
        if norm_path(home) != norm_path(CODEX_HOME):
            record["codex_home"] = home
        records.append(record)

    # Pass 1b: threads created by the pane's own process at startup. Stronger than
    # the CWD bijection below, and it still works when many panes share a CWD or
    # the daemon has unloaded an idle thread.
    if unresolved_indices:
        starts = process_start_times(
            [matched_panes[i][1]["pid"] for i in unresolved_indices if matched_panes[i][1]]
        )
        named_by_home: dict[str, list[dict]] = {}
        still_unresolved: list[int] = []
        for idx in unresolved_indices:
            pane, master = matched_panes[idx]
            home = records[idx].get("codex_home", CODEX_HOME)
            if home not in named_by_home:
                named_by_home[home] = load_codex_named_threads(home)
            thread = codex_birth_session(
                pane,
                starts.get(master["pid"]) if master else None,
                named_by_home[home],
                claimed_ids,
            )
            if thread is None:
                still_unresolved.append(idx)
                continue
            claimed_ids.add(thread["id"])
            records[idx]["session_id"] = thread["id"]
            records[idx]["method"] = "birth+title"
            if os.path.exists(thread["rollout_path"]):
                records[idx]["transcript_path"] = thread["rollout_path"]
        unresolved_indices = still_unresolved

    # Pass 2: exact 1-to-1 CWD bijection against live top-level daemon locks.
    # Only fills unresolved panes when a CWD has exactly 1 unresolved Codex pane
    # and exactly 1 unclaimed top-level locked thread in the shared daemon.
    if unresolved_indices and daemons:
        daemon_locked: dict[str, dict] = {}
        for dpid in daemons:
            for path in open_by_pid.get(dpid, []):
                tid = codex_lock_id(path, homes)
                if tid:
                    if tid in claimed_ids or tid in daemon_locked:
                        continue
                    thread = state_threads.get(tid)
                    if not thread:
                        continue
                    if thread.get("archived", 0) != 0 or is_codex_subagent_source(
                        thread.get("source")
                    ):
                        continue
                    daemon_locked[tid] = thread

        panes_by_cwd: dict[str, list[int]] = {}
        for idx in unresolved_indices:
            panes_by_cwd.setdefault(norm_path(records[idx]["cwd"]), []).append(idx)

        threads_by_cwd: dict[str, list[dict]] = {}
        for thread in daemon_locked.values():
            threads_by_cwd.setdefault(norm_path(thread.get("cwd")), []).append(thread)

        for cwd_key, pane_idxs in panes_by_cwd.items():
            if len(pane_idxs) != 1:
                continue
            matching_threads = threads_by_cwd.get(cwd_key, [])
            if len(matching_threads) != 1:
                continue
            thread = matching_threads[0]
            rec = records[pane_idxs[0]]
            rec["session_id"] = thread["id"]
            rec["method"] = "daemon-lock"
            tpath = codex_transcript_path(
                thread["id"],
                thread.get("rollout_path"),
                state_threads=state_threads,
                home=rec.get("codex_home"),
            )
            if tpath:
                rec["transcript_path"] = tpath

    return records


def codex_hook() -> int:
    """Record Codex's stable SessionStart payload against its inherited tmux pane."""
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError):
        return 0  # a persistence helper must never prevent Codex startup

    session_id = payload.get("session_id")
    pane_id = os.environ.get("TMUX_PANE")
    if not (
        pane_id
        and isinstance(session_id, str)
        and UUID_PATTERN.match(session_id)
    ):
        return 0  # Codex outside tmux needs no registry entry

    procs = all_procs()
    daemons = codex_daemon_pids(procs)
    if find_ancestor_in(str(os.getppid()), procs, daemons) is not None:
        # Under Codex's shared managed app-server daemon, SessionStart runs in
        # the daemon's environment (inheriting whichever pane spawned the daemon
        # first), NOT the calling pane's environment. Refuse to poison that pane.
        return 0

    masters = cli_masters(procs, "codex")
    master_pid = find_ancestor_master(str(os.getppid()), procs, masters)
    if master_pid is None:
        pane_tty = run(tmux_cmd("display-message", "-p", "-t", pane_id, "#{pane_tty}")).strip()
        normalized = norm_tty(pane_tty)
        master_pid = next(
            (pid for pid, info in masters.items() if info["tty"] == normalized),
            None,
        )

    os.makedirs(STATE_DIR, exist_ok=True)
    lock_path = CODEX_REGISTRY + ".lock"
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(CODEX_REGISTRY) as fh:
                registry = json.load(fh)
        except (OSError, json.JSONDecodeError):
            registry = {"version": 1, "panes": {}}
        if not isinstance(registry.get("panes"), dict):
            registry["panes"] = {}

        registry["version"] = 1
        registry["panes"][pane_id] = {
            "session_id": session_id,
            "transcript_path": payload.get("transcript_path"),
            "cwd": payload.get("cwd"),
            "source": payload.get("source"),
            "master_pid": int(master_pid) if master_pid else None,
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if len(registry["panes"]) > KEEP_CODEX_REGISTRY:
            newest = sorted(
                registry["panes"].items(),
                key=lambda item: item[1].get("updated", ""),
                reverse=True,
            )[:KEEP_CODEX_REGISTRY]
            registry["panes"] = dict(newest)
        atomic_json_write(CODEX_REGISTRY, registry)
        fcntl.flock(lock, fcntl.LOCK_UN)
    return 0


# --------------------------------------------------------------------------- #
# Antigravity CLI (agy) detection
# --------------------------------------------------------------------------- #
def agy_conversation_path(session_id: str | None) -> str | None:
    if not session_id or not UUID_PATTERN.match(session_id):
        return None
    for ext in (".db", ".pb"):
        candidate = os.path.join(AGY_CONVERSATIONS, f"{session_id}{ext}")
        if os.path.exists(candidate):
            return candidate
    return None


def load_agy_titles(conversation_ids: set[str]) -> dict[str, str]:
    """Read human-readable titles from conversation_summaries.db (fail-open)."""
    ids = [cid for cid in conversation_ids if UUID_PATTERN.match(cid)]
    if not ids:
        return {}
    con = open_sqlite_ro(AGY_SUMMARIES_DB)
    if con is None:
        return {}
    titles: dict[str, str] = {}
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = con.execute(
            f"SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN ({placeholders})",
            ids,
        ).fetchall()
        for cid, title in rows:
            if isinstance(cid, str) and isinstance(title, str) and title.strip():
                titles[cid] = title.strip()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    return titles


def agy_presence_lock_id(open_paths: list[str]) -> str | None:
    """Return the exact conversation UUID held via presence/<uuid>.lock."""
    prefix = norm_path(AGY_PRESENCE) + os.sep
    raw_prefix = AGY_PRESENCE + os.sep
    found: set[str] = set()
    for path in open_paths:
        if not path.endswith(".lock"):
            continue
        if path.startswith(raw_prefix) or path.startswith(prefix):
            cid = os.path.basename(path)[:-5]
            if UUID_PATTERN.match(cid):
                found.add(cid)
    return next(iter(found)) if len(found) == 1 else None


def detect_agy(
    panes: list[dict],
    procs: dict[str, tuple[str, str, str]],
    env_cache: dict[str, dict[str, str]] | None = None,
) -> list[dict]:
    masters = cli_masters(procs, "agy")
    by_tty = pick_tty_master(masters, procs)

    matched_panes: list[tuple[dict, dict | None]] = []
    for pane in panes:
        master = by_tty.get(norm_tty(pane["tty"]))
        is_agy_cmd = pane["command"] in ("agy", "antigravity")
        if not master and not is_agy_cmd:
            continue
        matched_panes.append((pane, master))
    if not matched_panes:
        return []

    master_pids = [m["pid"] for _, m in matched_panes if m is not None]
    open_by_pid = batch_lsof(master_pids)

    # First resolve via presence lock and argv.
    resolved_rows: list[tuple[dict, dict | None, str | None, str]] = []
    need_env_fallback = False
    for pane, master in matched_panes:
        session_id: str | None = None
        method = "unresolved"
        if master:
            lock_id = agy_presence_lock_id(open_by_pid.get(master["pid"], []))
            if lock_id:
                session_id = lock_id
                method = "presence"
            elif master["argv_id"]:
                session_id = master["argv_id"]
                method = "argv"
            else:
                need_env_fallback = True
        resolved_rows.append((pane, master, session_id, method))

    # Optional child-env fallback only if any master wasn't resolved by presence/argv.
    tty_env_sid: dict[str, str] = {}
    if need_env_fallback:
        if env_cache is None:
            env_cache = scan_process_env(
                ("ANTIGRAVITY_ROOT_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID")
            )
        for var in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID"):
            for env_pid, cid in env_cache.get(var, {}).items():
                if not UUID_PATTERN.match(cid):
                    continue
                mpid = find_ancestor_master(env_pid, procs, masters)
                if mpid:
                    tty_env_sid[masters[mpid]["tty"]] = cid

    conv_ids = {
        sid
        for _, _, sid, _ in resolved_rows
        if sid is not None
    } | set(tty_env_sid.values())
    titles = load_agy_titles(conv_ids) if conv_ids else {}

    records: list[dict] = []
    for pane, master, session_id, method in resolved_rows:
        if not session_id and master and master["tty"] in tty_env_sid:
            session_id = tty_env_sid[master["tty"]]
            method = "env"
        conv_path = agy_conversation_path(session_id)
        pane_title = pane["title"]
        db_title = titles.get(session_id or "")
        if db_title and (not pane_title or pane_title == "agy" or pane_title.startswith("agy ")):
            pane_title = db_title
        records.append(
            pane_record(
                pane,
                "agy",
                session_id,
                method,
                transcript_path=conv_path,
                title=pane_title,
            )
        )
    return records


def detect_asleep(
    panes: list[dict],
    live_pane_ids: set[str],
    clear_woken: bool = False,
) -> list[dict]:
    """Preserve asleep agent panes persisted via @agent_* tmux pane user options."""
    records: list[dict] = []
    for pane in panes:
        if pane.get("agent_state") != "asleep":
            continue
        if pane["pane_id"] in live_pane_ids:
            if clear_woken:
                clear_pane_sleep_metadata(pane["pane_id"])
            continue
        agent = pane.get("agent_kind") or ""
        if agent not in AGENTS:
            continue
        session_id = pane.get("agent_session_id") or None
        if session_id and not UUID_PATTERN.match(session_id):
            session_id = None
        records.append(
            pane_record(
                pane,
                agent,
                session_id,
                "asleep",
                transcript_path=pane.get("agent_transcript_path") or None,
                config_dir=pane.get("agent_config_dir") or None,
                cwd=pane.get("agent_cwd") or pane["cwd"],
                title=pane.get("agent_title") or pane["title"],
                state="asleep",
                codex_home=pane.get("agent_codex_home") or None,
                rescue_path=pane.get("agent_rescue_path") or None,
            )
        )
    return records


def detect(clear_woken: bool = False) -> list[dict]:
    """Return one record per live or asleep Claude, Codex, or agy tmux pane."""
    procs = all_procs()
    panes = tmux_panes()
    # One shared env scan is only triggered lazily if needed by Claude or agy.
    live_records = (
        detect_claude(panes, procs)
        + detect_codex(panes, procs)
        + detect_agy(panes, procs)
    )
    live_pane_ids = {rec["pane_id"] for rec in live_records}
    asleep_records = detect_asleep(panes, live_pane_ids, clear_woken=clear_woken)
    records = live_records + asleep_records
    return sorted(
        records,
        key=lambda record: (
            record["session"],
            int(record["window_index"]),
            int(record["pane_index"]),
        ),
    )


# --------------------------------------------------------------------------- #
# Resurrect save validation
# --------------------------------------------------------------------------- #
def resurrect_dir_path() -> str:
    """Mirror tmux-resurrect's directory resolution."""
    override = os.environ.get("AGENT_RESURRECT_DIR")
    if override:
        return override
    configured = run(tmux_cmd("show-option", "-gqv", "@resurrect-dir")).strip()
    if configured:
        return os.path.expandvars(os.path.expanduser(configured))
    legacy = os.path.join(HOME, ".tmux", "resurrect")
    if os.path.isdir(legacy):
        return legacy
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share")
    return os.path.join(xdg, "tmux", "resurrect")


def save_section_counts(path: str) -> dict[str, int] | None:
    counts = {"pane": 0, "window": 0, "state": 0}
    try:
        with open(path, errors="replace") as fh:
            for line in fh:
                kind = line.split("\t", 1)[0]
                if kind in counts:
                    counts[kind] += 1
    except OSError:
        return None
    return counts


def save_is_structurally_healthy(counts: dict[str, int] | None) -> bool:
    """Sections are dumped panes -> windows -> state, so a save that still has
    its trailing state line was written to completion; a missing tail means
    the dump was cut off mid-write."""
    return bool(counts and counts["pane"] and counts["window"] and counts["state"])


def newest_healthy_save(directory: str) -> str | None:
    saves = glob.glob(os.path.join(directory, "tmux_resurrect_*.txt"))
    for path in sorted(saves, reverse=True):
        if save_is_structurally_healthy(save_section_counts(path)):
            return path
    return None


def repoint_last(last: str, healthy: str) -> None:
    tmp = f"{last}.{os.getpid()}.tmp"
    try:
        os.remove(tmp)
    except OSError:
        pass
    os.symlink(os.path.basename(healthy), tmp)
    os.replace(tmp, last)


def check_resurrect_save(live_agent_panes: int = 0) -> None:
    """Guard `last` against corrupt resurrect saves; alarm as a side effect.

    On structural failure (missing/broken `last`, unreadable, empty, or cut-off
    save), repoint `last` to the newest structurally healthy save so boot
    restore ignores corrupt data unattended. On a live-count cross-check
    failure, warn without repointing (an older save is not more truthful about
    current workspace growth).
    """
    directory = resurrect_dir_path()
    last = os.path.join(directory, "last")
    problem: str | None = None
    should_repoint = False

    if not os.path.islink(last) and not os.path.exists(last):
        if glob.glob(os.path.join(directory, "tmux_resurrect_*.txt")):
            problem = "saves exist but the `last` symlink is missing"
            should_repoint = True
        else:
            return  # no resurrect saves yet; nothing to validate
    else:
        target = os.path.realpath(last)
        if not os.path.exists(target):
            problem = f"`last` symlink is broken ({os.path.basename(target)} missing)"
            should_repoint = True
        else:
            counts = save_section_counts(target)
            name = os.path.basename(target)
            if counts is None:
                problem = f"cannot read save {name}"
                should_repoint = True
            elif not save_is_structurally_healthy(counts):
                problem = (
                    f"save {name} is degraded (panes={counts['pane']} "
                    f"windows={counts['window']} state={counts['state']}) — "
                    "cut off mid-write; the machine may be resource-constrained"
                )
                should_repoint = True
            elif (
                live_agent_panes
                and counts["pane"] < live_agent_panes
                and time.time() - os.path.getmtime(target) < 120
            ):
                problem = (
                    f"save {name} has a truncated pane list "
                    f"({counts['pane']} panes recorded, {live_agent_panes} "
                    "agent panes live right now)"
                )
                should_repoint = False

    if not problem:
        return

    if should_repoint:
        healthy = newest_healthy_save(directory)
        if healthy and os.path.realpath(last) != os.path.realpath(healthy):
            repoint_last(last, healthy)
            problem += f"; repointed last -> {os.path.basename(healthy)}"
        elif not healthy:
            problem += "; NO healthy save available to fall back to"

    log(f"[save-check] WARNING: {problem}")
    subprocess.run(
        tmux_cmd(
            "display-message",
            "-d",
            "15000",
            f"⚠ claude-sessions: {problem}",
        )
    )


# --------------------------------------------------------------------------- #
# Snapshot
# --------------------------------------------------------------------------- #
def snapshot() -> int:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(SNAPSHOT_LOCK, "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("[snapshot] skipped: another snapshot is already running")
            return 0
        return snapshot_locked()


def capture_windows() -> list[dict]:
    """Window names, layouts, and rename settings, via a single tmux call."""
    fmt = "\t".join(
        (
            "#{session_name}",
            "#{window_index}",
            "#{window_name}",
            "#{window_layout}",
            "#{automatic-rename}",
        )
    )
    windows = []
    for line in run(tmux_cmd("list-windows", "-a", "-F", fmt)).splitlines():
        fields = (line.split("\t") + [""] * 5)[:5]
        windows.append(
            dict(
                zip(
                    ("session", "window_index", "name", "layout", "automatic_rename"),
                    fields,
                )
            )
        )
    return windows


def snapshot_locked() -> int:
    records = detect(clear_woken=True)
    resolved = [record for record in records if record["session_id"]]
    asleep_count = sum(1 for record in records if record.get("state") == "asleep")
    awake_count = len(records) - asleep_count
    agent_counts = {
        agent: sum(1 for record in records if record["agent"] == agent)
        for agent in AGENTS
    }
    resolved_counts = {
        agent: sum(1 for record in resolved if record["agent"] == agent)
        for agent in AGENTS
    }
    manifest = {
        "version": 2,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": os.uname().nodename,
        "agent_panes": len(records),
        "awake_panes": awake_count,
        "asleep_panes": asleep_count,
        "claude_panes": agent_counts["claude"],
        "codex_panes": agent_counts["codex"],
        "agy_panes": agent_counts["agy"],
        "resolved": len(resolved),
        "panes": records,
        "windows": capture_windows(),
    }
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    history_path = os.path.join(STATE_DIR, f"manifest-{stamp}.json")
    atomic_json_write(history_path, manifest)
    atomic_json_write(LATEST, manifest)

    # Age-based retention with a count floor.
    history = sorted(glob.glob(os.path.join(STATE_DIR, "manifest-*.json")))
    cutoff = time.time() - KEEP_DAYS * 86400
    for old in history[:-KEEP_HISTORY]:
        try:
            if os.path.getmtime(old) < cutoff:
                os.remove(old)
        except OSError:
            pass

    unresolved = len(records) - len(resolved)
    state_note = f" [{awake_count} awake, {asleep_count} asleep]" if asleep_count else ""
    message = (
        f"[snapshot] {len(resolved)}/{len(records)} agent panes resolved{state_note} "
        f"({resolved_counts['claude']}/{agent_counts['claude']} Claude, "
        f"{resolved_counts['codex']}/{agent_counts['codex']} Codex, "
        f"{resolved_counts['agy']}/{agent_counts['agy']} agy) -> {LATEST}"
    )
    if unresolved:
        message += f" ({unresolved} unresolved)"
    log(message)
    check_resurrect_save(live_agent_panes=len(records))
    return 0


# --------------------------------------------------------------------------- #
# Restore
# --------------------------------------------------------------------------- #
def pane_state(target: str) -> tuple[str, str] | None:
    """Return (current_command, current_path) for a live pane, or None if absent."""
    result = subprocess.run(
        tmux_cmd(
            "display-message",
            "-p",
            "-t",
            target,
            "#{pane_current_command}\t#{pane_current_path}",
        ),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    command, _, path = result.stdout.strip().partition("\t")
    return command, path


def is_shell_command(command: str) -> bool:
    return command in SHELLS or os.path.basename(command) in SHELLS


def is_known_busy_command(command: str) -> bool:
    base = os.path.basename(command)
    return (
        base in INTERACTIVE_BUSY_CMDS
        or bool(VERSION_RE.match(command))
        or base.startswith("codex")
    )


def find_target(record: dict) -> str | None:
    """Locate the restored pane. Prefer indexes, then window name + pane index."""
    primary = f"{record['session']}:{record['window_index']}.{record['pane_index']}"
    if pane_state(primary) is not None:
        return primary
    fmt = "#{session_name}\t#{window_name}\t#{pane_index}\t#{session_name}:#{window_index}.#{pane_index}"
    for line in run(tmux_cmd("list-panes", "-a", "-F", fmt)).splitlines():
        session, window_name, pane_index, address = (line.split("\t") + [""] * 4)[:4]
        if (
            session == record["session"]
            and window_name == record["window_name"]
            and pane_index == record["pane_index"]
        ):
            return address
    return None


def wait_for_pane_shell(
    target: str, deadline: float
) -> tuple[str, str] | None:
    """Wait briefly if a freshly booted shell is still running rc init commands."""
    state = pane_state(target)
    if state is None:
        return None
    command, _ = state
    if is_shell_command(command) or is_known_busy_command(command):
        return state
    while time.monotonic() < deadline:
        time.sleep(0.4)
        state = pane_state(target)
        if state is None:
            return None
        command, _ = state
        if is_shell_command(command) or is_known_busy_command(command):
            return state
    return state


def transcript_for(
    record: dict,
    agent: str,
    session_id: str | None,
    codex_state: dict[str, dict] | None = None,
) -> str | None:
    if not session_id:
        return None
    if agent == "claude":
        return claude_transcript_path(
            record["cwd"], session_id, record.get("config_dir")
        )
    if agent == "codex":
        resumable, path = codex_session_resumable(
            session_id,
            record.get("transcript_path"),
            state_threads=codex_state,
            home=record.get("codex_home"),
        )
        return path or (f"sqlite:{session_id}" if resumable else None)
    if agent == "agy":
        return agy_conversation_path(session_id)
    return None


def restore_command_for(
    record: dict, agent: str, session_id: str | None, has_transcript: bool
) -> str:
    if agent == "claude":
        cmd = f"claude --resume {shlex.quote(session_id)}" if has_transcript and session_id else "claude"
        config_dir = record.get("config_dir")
        if config_dir and norm_path(config_dir) != norm_path(CLAUDE_DEFAULT_CONFIG_DIR):
            cmd = f"env CLAUDE_CONFIG_DIR={shlex.quote(config_dir)} {cmd}"
        return cmd
    if agent == "codex":
        cmd = f"codex resume {shlex.quote(session_id)}" if has_transcript and session_id else "codex"
        home = record.get("codex_home")
        if home and norm_path(home) != norm_path(CODEX_HOME):
            cmd = f"env CODEX_HOME={shlex.quote(home)} {cmd}"
        return cmd
    if agent == "agy":
        return f"agy --conversation={shlex.quote(session_id)}" if has_transcript and session_id else "agy"
    return ""


def claude_screen_looks_ready(screen: str) -> bool:
    if any(marker in screen for marker in RESUME_PROMPT_MARKERS):
        return False
    lower = screen.lower()
    return ("❯" in screen) and any(marker in lower for marker in CLAUDE_READY_MARKERS)


def load_arche_briefs(path: str | None = None) -> dict[str, dict]:
    briefs_path = path or os.environ.get("ARCHE_BRIEFS_PATH") or ARCHE_BRIEFS_PATH
    try:
        with open(briefs_path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(raw, dict) and isinstance(raw.get("briefs"), dict):
        return raw["briefs"]
    return raw if isinstance(raw, dict) else {}


def find_rescue_file(
    session_id: str | None, rescue_dir: str | None = None
) -> str | None:
    if not session_id or len(session_id) < 8:
        return None
    base = rescue_dir or os.environ.get("ARCHE_RESCUE_DIR") or ARCHE_RESCUE_DIR
    if not os.path.isdir(base):
        return None
    prefix = session_id[:8].lower()
    matches = sorted(glob.glob(os.path.join(base, f"*{prefix}*.txt")))
    return matches[0] if matches else None


def short_home(path: str) -> str:
    if path.startswith(HOME + os.sep):
        return "~" + path[len(HOME) :]
    return path


def wrap_card_line(prefix: str, text: str, width: int = 72) -> list[str]:
    cleaned = " ".join(text.split())
    if not cleaned:
        return []
    avail = max(24, width - len(prefix))
    lines: list[str] = []
    words = cleaned.split(" ")
    cur = ""
    for word in words:
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= avail:
            cur += " " + word
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    indent = " " * len(prefix)
    return [f"{prefix}{lines[0]}"] + [f"{indent}{ln}" for ln in lines[1:3]]


def format_sleep_card(
    record: dict,
    brief: dict | None,
    target: str,
    has_transcript: bool,
    rescue_path: str | None,
) -> str:
    agent = record.get("agent", "claude")
    sid = record.get("session_id") or ""
    sid_short = sid[:8] if sid else "unresolved"
    cwd = short_home(str(record.get("cwd") or ""))
    title = (
        (brief.get("name") if isinstance(brief, dict) else None)
        or record.get("title")
        or agent
    )
    area = brief.get("area") if isinstance(brief, dict) else None
    weight = brief.get("weight") if isinstance(brief, dict) else None

    meta_parts = [f"{agent}", f"({target})", sid_short]
    if area:
        meta_parts.append(str(area))
    if weight is not None:
        meta_parts.append(f"w={weight}")
    meta = " · ".join(meta_parts)

    if not has_transcript:
        color = "\033[1;33m"  # bold yellow
        badge = "⚠ RESCUE ONLY (transcript purged)"
    else:
        color = "\033[1;36m"  # bold cyan
        badge = "💤 ASLEEP"
    reset = "\033[0m"
    dim = "\033[2m"

    out = [f"{color}╭─ {badge} · {meta}{reset}"]
    out.append(f"{color}│{reset} \033[1m{title[:74]}{reset}")
    if isinstance(brief, dict):
        if brief.get("state"):
            for ln in wrap_card_line("State: ", str(brief["state"])):
                out.append(f"{color}│{reset} {ln}")
        if brief.get("next"):
            for ln in wrap_card_line("Next:  ", str(brief["next"])):
                out.append(f"{color}│{reset} {ln}")
        if brief.get("cost") and (weight or 0) >= 2:
            for ln in wrap_card_line("Cost:  ", str(brief["cost"])):
                out.append(f"{color}│{reset} {dim}{ln}{reset}")
        if brief.get("maybeHandled"):
            out.append(f"{color}│{reset} {dim}Note:  Arche flagged this as possibly handled/done.{reset}")
    out.append(f"{color}│{reset} {dim}Dir:   {cwd}{reset}")
    if has_transcript:
        out.append(f"{color}╰─ Press Enter to wake (saved ✓) · Ctrl-C to stay in shell{reset}")
    elif rescue_path:
        out.append(f"{color}│{reset} Rescue: {short_home(rescue_path)}")
        out.append(f"{color}╰─ Press Enter to read rescue capture (blank agent NOT staged){reset}")
    else:
        out.append(f"{color}╰─ Transcript missing on disk — blank agent NOT staged{reset}")
    return "\n".join(out)


def sleep_command_for(
    record: dict,
    agent: str,
    session_id: str | None,
    has_transcript: bool,
    current_path: str,
    rescue_path: str | None,
) -> str:
    """Build the command staged on the prompt in asleep mode (never launches blank agent on missing transcript)."""
    cwd = record.get("cwd") or current_path
    if has_transcript and session_id:
        cmd = restore_command_for(record, agent, session_id, True)
        if cwd and current_path != cwd:
            cmd = f"cd {shlex.quote(cwd)} && {cmd}"
        return cmd
    if rescue_path:
        return f"less {shlex.quote(rescue_path)}"
    sid_note = session_id[:8] if session_id else "unknown"
    return f"# missing {agent} transcript ({sid_note}); inspect {shlex.quote(cwd)}"


def stage_sleep_pane(
    target: str,
    pane_tty: str,
    card: str,
    command: str,
) -> None:
    """Print brief card directly to pane TTY (zero shell history noise), redraw prompt, and stage command without Enter."""
    wrote_tty = False
    if pane_tty and os.path.exists(pane_tty):
        try:
            with open(pane_tty, "w", encoding="utf-8", errors="replace") as tty_fh:
                tty_fh.write("\033[2J\033[H" + card.replace("\n", "\r\n") + "\r\n")
                tty_fh.flush()
            wrote_tty = True
        except OSError:
            wrote_tty = False
    if wrote_tty:
        # Empty Enter asks the shell to draw a clean prompt directly under the card
        # without adding any command to shell history.
        subprocess.run(tmux_cmd("send-keys", "-t", target, "Enter"))
        time.sleep(0.06)
    subprocess.run(tmux_cmd("send-keys", "-t", target, "-l", "--", command))


def answer_resume_prompts(
    targets: list[str],
    choice: str = "summary",
    timeout: float = PROMPT_TIMEOUT,
    poll: float = PROMPT_POLL_SECONDS,
) -> list[str]:
    """Watch panes for Claude's resume-mode menu and confirm `choice` on each.

    Drops panes early once they have settled at Claude's interactive prompt for
    two consecutive polls without showing the menu, so normal boots finish in
    seconds rather than blocking for the full timeout.
    """
    pending = dict.fromkeys(targets)
    ready_polls: dict[str, int] = {}
    answered: list[str] = []
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        for target in list(pending):
            result = subprocess.run(
                tmux_cmd("capture-pane", "-p", "-t", target),
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                del pending[target]  # pane disappeared
                continue
            screen = result.stdout
            if all(marker in screen for marker in RESUME_PROMPT_MARKERS):
                keys = ["Down", "Enter"] if choice == "full" else ["Enter"]
                subprocess.run(tmux_cmd("send-keys", "-t", target, *keys))
                answered.append(target)
                del pending[target]
                where = run(
                    tmux_cmd(
                        "display-message",
                        "-p",
                        "-t",
                        target,
                        "#{session_name}:#{window_index} #{window_name} — #{pane_title}",
                    )
                ).strip()
                log(f"[answer-prompts] {choice}: {target} {where[:90]}")
            elif claude_screen_looks_ready(screen):
                ready_polls[target] = ready_polls.get(target, 0) + 1
                if ready_polls[target] >= 2:
                    del pending[target]
            else:
                ready_polls[target] = 0
        if pending:
            time.sleep(poll)
    return answered


def live_agent_ttys(procs: dict[str, tuple[str, str, str]]) -> set[str]:
    """Normalized TTYs currently hosting any interactive Claude, Codex, or agy."""
    ttys: set[str] = set()
    for agent in AGENTS:
        for info in cli_masters(procs, agent).values():
            ttys.add(info["tty"])
    return ttys


def restore(
    dry: bool = False,
    mode: str | None = None,
    only_targets: set[str] | None = None,
) -> int:
    effective_mode = (mode or os.environ.get("AGENT_RESTORE_MODE") or RESTORE_MODE).lower()
    if effective_mode not in ("sleep", "awake"):
        log(f"[restore] invalid mode '{effective_mode}' (expected sleep or awake)")
        return 2
    manifest_path = (
        os.environ.get("AGENT_SESSIONS_MANIFEST")
        or os.environ.get("CLAUDE_SESSIONS_MANIFEST")
        or LATEST
    )
    if not os.path.exists(manifest_path):
        log(f"[restore] no manifest at {manifest_path}; nothing to do")
        return 0
    with open(manifest_path) as fh:
        manifest = json.load(fh)
    panes = manifest.get("panes", [])
    if not panes:
        log("[restore] manifest has no agent panes")
        return 0

    if not dry:
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            shutil.copy(manifest_path, os.path.join(STATE_DIR, "restored-from.json"))
        except OSError as exc:
            log(f"[restore] could not pin manifest: {exc}")
        time.sleep(SETTLE_SECONDS)

    codex_ids = {
        rec["session_id"]
        for rec in panes
        if rec.get("agent") == "codex" and rec.get("session_id")
    }
    codex_state: dict[str, dict] = {}
    if codex_ids:
        for home in {rec.get("codex_home") or CODEX_HOME for rec in panes}:
            codex_state.update(load_codex_state_threads(codex_ids, home))

    briefs = load_arche_briefs() if effective_mode == "sleep" else {}

    live_panes = tmux_panes()
    by_primary: dict[str, dict] = {}
    by_name: dict[tuple[str, str, str], dict] = {}
    for pane in live_panes:
        addr = f"{pane['session']}:{pane['window_index']}.{pane['pane_index']}"
        by_primary[addr] = pane
        by_name.setdefault(
            (pane["session"], pane["window_name"], pane["pane_index"]), pane
        )
    agent_ttys = live_agent_ttys(all_procs())

    shell_deadline = time.monotonic() + SHELL_WAIT_SECONDS
    resumed = {agent: 0 for agent in AGENTS}
    fresh = {agent: 0 for agent in AGENTS}
    rescued = 0
    skipped = 0
    missing = 0  # recorded panes with no home in the restored layout
    watch_targets: list[str] = []  # Claude panes we resumed; only they get the menu

    for record in panes:
        # Version-1 manifests contained only Claude records and no agent field.
        agent = record.get("agent", "claude")
        if agent not in AGENTS:
            skipped += 1
            continue

        primary = f"{record['session']}:{record['window_index']}.{record['pane_index']}"
        if only_targets and primary not in only_targets and record.get("pane_id") not in only_targets:
            continue

        pane = by_primary.get(primary) or by_name.get(
            (record["session"], record["window_name"], record["pane_index"])
        )
        if pane is None:
            log(
                f"[restore] skip (pane not found): "
                f"{primary} {record.get('title', '')[:40]}"
            )
            missing += 1
            continue

        target = f"{pane['session']}:{pane['window_index']}.{pane['pane_index']}"
        # Skip panes already hosting an interactive agent on their TTY — even
        # when tmux reports `fish` because the agent runs inside `fish -C ...`.
        if norm_tty(pane["tty"]) in agent_ttys:
            skipped += 1
            continue

        current_command = pane["command"]
        current_path = pane["cwd"]
        if (
            not dry
            and not is_shell_command(current_command)
            and not is_known_busy_command(current_command)
        ):
            state = wait_for_pane_shell(target, shell_deadline)
            if state is None:
                skipped += 1
                continue
            current_command, current_path = state

        if not is_shell_command(current_command):
            skipped += 1
            continue

        session_id = record.get("session_id")
        cwd = record.get("cwd") or current_path
        transcript = transcript_for(record, agent, session_id, codex_state=codex_state)
        has_transcript = bool(transcript)
        rescue_path = (
            record.get("rescue_path") or find_rescue_file(session_id)
            if not has_transcript
            else None
        )

        if effective_mode == "sleep":
            if (
                pane.get("agent_state") == "asleep"
                and (pane.get("agent_session_id") or "") == (session_id or "")
            ):
                skipped += 1
                continue
            command = sleep_command_for(
                record, agent, session_id, has_transcript, current_path, rescue_path
            )
            brief = briefs.get(f"{agent}:{session_id}") if session_id else None
            if has_transcript:
                resumed[agent] += 1
            else:
                rescued += 1

            if dry:
                tag = agent
                if agent == "claude" and record.get("config_dir"):
                    tag = f"claude({os.path.basename(record['config_dir'])})"
                elif agent == "codex" and record.get("codex_home"):
                    tag = f"codex({os.path.basename(record['codex_home'])})"
                if has_transcript:
                    action = f"sleep {tag} {session_id[:8]}"
                elif rescue_path:
                    action = f"RESCUE {tag} {os.path.basename(rescue_path)}"
                else:
                    action = f"MISSING {tag} {(session_id or '?')[:8]}"
                label = (brief.get("name") if isinstance(brief, dict) else None) or record.get("title", "")
                print(f"[dry-run] {target:<16} {action:<36} {label[:42]}")
                continue

            enriched = dict(record)
            if transcript and not str(transcript).startswith("sqlite:"):
                enriched["transcript_path"] = transcript
            display_title = (brief.get("name") if isinstance(brief, dict) else None) or record.get("title")
            set_pane_sleep_metadata(
                target,
                enriched,
                rescue_path=rescue_path,
                display_title=display_title,
            )
            card = format_sleep_card(enriched, brief, target, has_transcript, rescue_path)
            stage_sleep_pane(target, pane["tty"], card, command)
            continue

        # Awake mode (opt-in): still guard missing transcripts with rescue file instead of launching blank agent.
        if not has_transcript and rescue_path:
            rescued += 1
            if dry:
                print(
                    f"[dry-run] {target:<16} RESCUE {agent} {os.path.basename(rescue_path):<28} "
                    f"{record.get('title', '')[:42]}"
                )
                continue
            set_pane_sleep_metadata(target, record, rescue_path=rescue_path)
            card = format_sleep_card(record, briefs.get(f"{agent}:{session_id}"), target, False, rescue_path)
            stage_sleep_pane(target, pane["tty"], card, f"less {shlex.quote(rescue_path)}")
            continue

        command = restore_command_for(record, agent, session_id, has_transcript)
        if current_path != cwd:
            command = f"cd {shlex.quote(cwd)} && {command}"

        bucket = resumed if has_transcript else fresh
        bucket[agent] += 1

        if dry:
            tag = agent
            if agent == "claude" and record.get("config_dir"):
                tag = f"claude({os.path.basename(record['config_dir'])})"
            action = f"resume {tag} {session_id[:8]}" if has_transcript else f"fresh {tag}"
            print(f"[dry-run] {target:<16} {action:<32} {record.get('title', '')[:42]}")
            continue

        clear_pane_sleep_metadata(target)
        subprocess.run(tmux_cmd("send-keys", "-t", target, "--", command, "Enter"))
        if agent == "claude" and has_transcript:
            watch_targets.append(target)
        time.sleep(STAGGER_SECONDS)

    resumed_total = sum(resumed.values())
    fresh_total = sum(fresh.values())
    if effective_mode == "sleep":
        verb = "would stage asleep" if dry else "staged asleep"
        summary = (
            f"[restore:sleep] {verb} {resumed_total + rescued} "
            f"({resumed_total} resumable: {resumed['claude']} Claude, "
            f"{resumed['codex']} Codex, {resumed['agy']} agy; {rescued} rescue/missing), "
            f"skipped {skipped} (already running), {missing} not found"
        )
    else:
        verb = "would launch" if dry else "launched"
        summary = (
            f"[restore:awake] {verb} {resumed_total + fresh_total} "
            f"({resumed_total} resumed: {resumed['claude']} Claude, "
            f"{resumed['codex']} Codex, {resumed['agy']} agy; {fresh_total} fresh, "
            f"{rescued} rescue-guarded), skipped {skipped} (already running), {missing} not found"
        )
    if dry:
        print(summary)
    else:
        log(summary)
    if missing:
        warn = (
            f"[restore] WARNING: {missing} recorded agent panes had no home in "
            "the restored layout — the layout is likely truncated. After "
            "recovering it (see save-check / newest healthy save), rerun: "
            f"AGENT_SESSIONS_MANIFEST={os.path.join(STATE_DIR, 'restored-from.json')} "
            "claude-sessions.py restore"
        )
        print(warn) if dry else log(warn)
    if not dry and effective_mode == "awake" and watch_targets and RESUME_CHOICE != "off":
        answered = answer_resume_prompts(watch_targets, RESUME_CHOICE)
        if answered:
            log(
                f"[restore] answered resume-mode menu ({RESUME_CHOICE}) "
                f"on {len(answered)} Claude panes"
            )
    return 0


def wake_cmd(targets: list[str]) -> int:
    """Wake one or more asleep panes by executing their saved resume command."""
    if not targets:
        print("usage: claude-sessions.py wake <session:win.pane|%pane_id> [...]")
        return 2
    panes = tmux_panes()
    by_addr = {
        f"{p['session']}:{p['window_index']}.{p['pane_index']}": p for p in panes
    }
    by_id = {p["pane_id"]: p for p in panes}
    agent_ttys = live_agent_ttys(all_procs())

    woken = 0
    for raw in targets:
        pane = by_addr.get(raw) or by_id.get(raw)
        if pane is None:
            log(f"[wake] pane not found: {raw}")
            continue
        target = f"{pane['session']}:{pane['window_index']}.{pane['pane_index']}"
        if norm_tty(pane["tty"]) in agent_ttys:
            log(f"[wake] already running: {target}")
            continue
        if pane.get("agent_state") != "asleep":
            log(f"[wake] pane is not marked asleep: {target}")
            continue
        agent = pane.get("agent_kind") or ""
        sid = pane.get("agent_session_id") or None
        record = {
            "agent": agent,
            "session_id": sid,
            "cwd": pane.get("agent_cwd") or pane["cwd"],
            "config_dir": pane.get("agent_config_dir") or None,
            "codex_home": pane.get("agent_codex_home") or None,
            "transcript_path": pane.get("agent_transcript_path") or None,
        }
        transcript = transcript_for(record, agent, sid)
        if not transcript:
            rescue = pane.get("agent_rescue_path") or find_rescue_file(sid)
            log(
                f"[wake] REFUSED blank launch for {target} ({agent} {sid}): "
                f"transcript missing on disk (rescue={rescue or 'none'})"
            )
            continue
        cmd = restore_command_for(record, agent, sid, True)
        if record["cwd"] and pane["cwd"] != record["cwd"]:
            cmd = f"cd {shlex.quote(record['cwd'])} && {cmd}"
        clear_pane_sleep_metadata(target)
        # Clear any staged input line cleanly, then launch exact resume command.
        subprocess.run(tmux_cmd("send-keys", "-t", target, "C-u"))
        time.sleep(0.04)
        subprocess.run(tmux_cmd("send-keys", "-t", target, "-l", "--", cmd))
        subprocess.run(tmux_cmd("send-keys", "-t", target, "Enter"))
        log(f"[wake] launched {agent} {sid[:8]} in {target}")
        woken += 1
        time.sleep(STAGGER_SECONDS)
    return 0 if woken or not targets else 1


# --------------------------------------------------------------------------- #
# List & Status
# --------------------------------------------------------------------------- #
def list_live() -> int:
    records = detect()
    for record in records:
        session_id = record["session_id"] or "?" * 8
        location = f"{record['session']}:{record['window_index']}.{record['pane_index']}"
        agent_label = record["agent"]
        if record.get("config_dir") or record.get("codex_home"):
            agent_label = f"{agent_label}*"
        if record.get("state") == "asleep":
            agent_label = f"{agent_label}/z"
        print(
            f"  {agent_label:<10} {record['method']:<12} {session_id[:8]}  "
            f"{location:<10} {record['window_name'][:14]:<14} {record['title'][:40]}"
        )
    resolved = sum(1 for record in records if record["session_id"])
    asleep = sum(1 for record in records if record.get("state") == "asleep")
    counts = {a: sum(1 for r in records if r["agent"] == a) for a in AGENTS}
    res_counts = {
        a: sum(1 for r in records if r["agent"] == a and r["session_id"])
        for a in AGENTS
    }
    state_note = f", {len(records) - asleep} awake / {asleep} asleep" if asleep else ""
    print(
        f"  -> {resolved}/{len(records)} resolved{state_note} "
        f"({res_counts['claude']}/{counts['claude']} Claude, "
        f"{res_counts['codex']}/{counts['codex']} Codex, "
        f"{res_counts['agy']}/{counts['agy']} agy)"
    )
    return 0


def format_age(seconds: float) -> str:
    if seconds < 90:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400 * 2:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def status_cmd(argv: list[str]) -> int:
    """Check save freshness, resurrect health, live detection, and recent warnings."""
    max_age_min = MAX_SAVE_AGE_MINUTES
    it = iter(argv)
    for arg in it:
        if arg == "--max-age-minutes":
            max_age_min = float(next(it, max_age_min))

    tmux_alive = bool(run(tmux_cmd("list-sessions")).strip())
    issues: list[str] = []
    now = time.time()

    # 1. Resurrect save health & age
    rdir = resurrect_dir_path()
    last = os.path.join(rdir, "last")
    if not os.path.islink(last) and not os.path.exists(last):
        resurrect_summary = f"missing ({last})"
        if tmux_alive:
            issues.append("resurrect `last` symlink is missing")
    else:
        target = os.path.realpath(last)
        if not os.path.exists(target):
            resurrect_summary = f"BROKEN -> {os.path.basename(target)}"
            issues.append(f"resurrect `last` symlink is broken ({os.path.basename(target)})")
        else:
            counts = save_section_counts(target)
            age_s = max(0.0, now - os.path.getmtime(target))
            healthy = save_is_structurally_healthy(counts)
            cstr = (
                f"panes={counts['pane']} windows={counts['window']} state={counts['state']}"
                if counts
                else "unreadable"
            )
            resurrect_summary = f"{os.path.basename(target)} ({format_age(age_s)} ago, {cstr})"
            if not healthy:
                issues.append(f"resurrect save {os.path.basename(target)} is degraded ({cstr})")
            if tmux_alive and age_s > max_age_min * 60:
                issues.append(
                    f"resurrect save is stale ({format_age(age_s)} old > {int(max_age_min)}m)"
                )

    # 2. Manifest freshness
    if not os.path.exists(LATEST):
        manifest_summary = f"missing ({LATEST})"
        if tmux_alive:
            issues.append("agent manifest latest.json is missing")
    else:
        try:
            with open(LATEST) as fh:
                manifest = json.load(fh)
            age_s = max(0.0, now - os.path.getmtime(LATEST))
            manifest_summary = (
                f"{format_age(age_s)} ago ({manifest.get('resolved', 0)}/"
                f"{manifest.get('agent_panes', 0)} agents: "
                f"{manifest.get('claude_panes', 0)} Claude, "
                f"{manifest.get('codex_panes', 0)} Codex, "
                f"{manifest.get('agy_panes', 0)} agy)"
            )
            if tmux_alive and age_s > max_age_min * 60:
                issues.append(
                    f"agent manifest is stale ({format_age(age_s)} old > {int(max_age_min)}m)"
                )
        except (OSError, json.JSONDecodeError) as exc:
            manifest_summary = f"unreadable ({exc})"
            issues.append(f"agent manifest unreadable: {exc}")

    # 3. Live summary
    live_summary = "tmux not running"
    if tmux_alive:
        records = detect()
        resolved = sum(1 for r in records if r["session_id"])
        counts = {a: sum(1 for r in records if r["agent"] == a) for a in AGENTS}
        res_counts = {
            a: sum(1 for r in records if r["agent"] == a and r["session_id"])
            for a in AGENTS
        }
        live_summary = (
            f"{resolved}/{len(records)} resolved "
            f"({res_counts['claude']}/{counts['claude']} Claude, "
            f"{res_counts['codex']}/{counts['codex']} Codex, "
            f"{res_counts['agy']}/{counts['agy']} agy)"
        )

    # 4. Recent warnings from hook.log (last 7 days if timestamped, else last 3 lines)
    recent_warnings: list[str] = []
    if os.path.exists(HOOK_LOG):
        cutoff_str = datetime.fromtimestamp(now - 7 * 86400).strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(HOOK_LOG, errors="replace") as fh:
                for line in fh:
                    if "WARNING" not in line:
                        continue
                    stripped = line.strip()
                    if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ", stripped):
                        if stripped[:19] >= cutoff_str:
                            recent_warnings.append(stripped)
        except OSError:
            pass

    print(f"tmux:      {'running' if tmux_alive else 'not running'}")
    print(f"resurrect: {resurrect_summary}")
    print(f"manifest:  {manifest_summary}")
    print(f"live:      {live_summary}")
    if recent_warnings:
        print(f"warnings (7d): {len(recent_warnings)}")
        for line in recent_warnings[-5:]:
            print(f"  {line}")
    for issue in issues:
        print(f"WARNING: {issue}")
    return 1 if issues else 0


def answer_prompts_cmd(argv: list[str]) -> int:
    """Manual sweep: answer the resume-mode menu on live Claude panes."""
    choice = RESUME_CHOICE if RESUME_CHOICE != "off" else "summary"
    timeout = 60.0
    targets: list[str] = []
    it = iter(argv)
    for arg in it:
        if arg == "--choice":
            choice = next(it, choice)
        elif arg == "--timeout":
            timeout = float(next(it, timeout))
        elif arg == "--targets":
            targets = [t for t in (next(it, "") or "").split(",") if t]
    if choice not in ("summary", "full"):
        log(f"[answer-prompts] invalid choice: {choice}")
        return 2
    if not targets:
        own_pane = os.environ.get("TMUX_PANE")
        procs = all_procs()
        claude_ttys = {info["tty"] for info in cli_masters(procs, "claude").values()}
        targets = [
            pane["pane_id"]
            for pane in tmux_panes()
            if (
                norm_tty(pane["tty"]) in claude_ttys
                or VERSION_RE.match(pane["command"])
                or pane["command"] == "claude"
            )
            and pane["pane_id"] != own_pane
        ]
    if not targets:
        log("[answer-prompts] no Claude panes found")
        return 0
    answered = answer_resume_prompts(targets, choice, timeout)
    log(
        f"[answer-prompts] answered ({choice}) on "
        f"{len(answered)}/{len(targets)} watched panes"
    )
    return 0


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "list"
    if command == "snapshot":
        return snapshot()
    if command == "restore":
        dry = "--dry-run" in sys.argv
        mode = None
        only_targets: set[str] | None = None
        it = iter(sys.argv[2:])
        for arg in it:
            if arg == "--mode":
                mode = next(it, None)
            elif arg.startswith("--mode="):
                mode = arg.split("=", 1)[1]
            elif arg == "--only":
                raw_only = next(it, "")
                only_targets = {t.strip() for t in raw_only.split(",") if t.strip()}
        return restore(dry=dry, mode=mode, only_targets=only_targets)
    if command == "wake":
        return wake_cmd(sys.argv[2:])
    if command == "list":
        return list_live()
    if command == "status":
        return status_cmd(sys.argv[2:])
    if command == "codex-hook":
        return codex_hook()
    if command == "answer-prompts":
        return answer_prompts_cmd(sys.argv[2:])
    print(__doc__)
    print(
        f"usage: {os.path.basename(sys.argv[0])} "
        "{snapshot|restore [--dry-run] [--mode sleep|awake] [--only a,b]|wake <target>...|"
        "list|status [--max-age-minutes N]|codex-hook|"
        "answer-prompts [--choice summary|full] [--timeout N] [--targets a,b]}"
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())

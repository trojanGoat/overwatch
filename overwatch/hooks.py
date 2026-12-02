"""Dev-side capture: Claude Code hooks, Antigravity hooks, git post-commit.

All are tiny short-lived processes that exit 0 no matter what, so they can
never block a commit or an agent turn. Token usage is collected at each Stop
from the agent's own local records (see tokens.py).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config, store, tokens

CLAUDE_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
AGY_EDIT_TOOLS = {"write_to_file", "replace_file_content", "multi_replace_file_content",
                  "sed_file", "notebook_edit"}
AGY_PATH_ARGS = ("TargetFile", "AbsolutePath", "FilePath", "Path", "File", "NotebookPath")


def is_browser_tool(name: str) -> bool:
    n = (name or "").lower()
    return ("browser" in n or n.startswith("mcp__playwright__") or n.startswith("mcp__claude-in-chrome__")
            or n.startswith("mcp__chrome") or "puppeteer" in n)


def _note_agent_browser(tool: str) -> None:
    """An agent is driving a browser right now. Tabs that open next on this
    machine belong to it (web.py reads this). Recorded for any folder,
    because agents often browse an app from another repo."""
    if not is_browser_tool(tool):
        return
    with store.Tx() as con:
        store.kv_set(con, "agent_browser:last", repr(time.time()))
        store.kv_set(con, "agent_browser:tool", tool[:80])


def _rel(root: Path, target: str) -> str:
    """A path inside the repo, relative to it. Files outside the repo are stored by
    name only: absolute paths show home folders, usernames and other projects."""
    try:
        return str(Path(target).resolve().relative_to(root))
    except (ValueError, OSError):
        return "(outside repo)/" + Path(str(target)).name


# ------------------------------------------------------------------ Claude

def _claude_attended() -> tuple[bool, dict]:
    """Is a human at this Claude session? Uses Claude Code's own flag, falling
    back to the entrypoint (cli/desktop/IDE = a person, sdk-* = a program)."""
    flag = os.environ.get("CLAUDE_CODE_SESSION_ATTENDED")
    entry = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "")
    info = {"attended": flag, "entrypoint": entry or None}
    if os.environ.get("OVERWATCH_AGENT") == "1":
        return False, info
    if flag in ("0", "1"):
        return flag == "1", info
    return entry in ("cli", "claude-desktop", "claude-vscode", "claude-jetbrains"), info


def _claude_tokens(con, app: str, kind: str, transcript: str) -> int:
    added = 0
    for path in tokens.claude_transcripts(transcript):
        key = f"claude:offset:{path}"
        offset = int(store.kv_get(con, key, "0") or 0)
        if path.stat().st_size < offset:  # rewritten/compacted: start over (ids dedupe)
            offset = 0
        recs, new_offset = tokens.read_claude(path, offset)
        for r in recs:
            added += store.add_tokens(con, app, kind, "claude", r)
        store.kv_set(con, key, str(new_offset))
    return added


def claude(stdin=None) -> None:
    data = json.load(stdin or sys.stdin)
    ev = data.get("hook_event_name", "")
    cwd = data.get("cwd") or os.getcwd()
    human_session, info = _claude_attended()
    kind = "dev" if human_session else "agent"
    session = (data.get("session_id") or "")[:36]

    target = cwd
    tool = data.get("tool_name", "")
    tin = data.get("tool_input") or {}
    if ev in ("PreToolUse", "PostToolUse"):
        _note_agent_browser(tool)
    if ev == "PostToolUse" and tool in CLAUDE_EDIT_TOOLS:
        target = tin.get("file_path") or tin.get("notebook_path") or cwd
    hit = config.find_app(target)
    if not hit:
        return
    root, app, cfg = hit

    with store.Tx() as con:
        if ev == "UserPromptSubmit":
            span = store.beat(con, app, kind, human=human_session)
            detail = {"tool": "claude", "session": session, "chars": len(data.get("prompt") or ""), **info}
            if cfg.get("log_prompts", True):
                detail["text"] = (data.get("prompt") or "")[:1000]
            store.event(con, app, kind, "claude", "prompt", detail, span)
        elif ev == "PostToolUse":
            span = store.beat(con, app, kind)
            if tool in CLAUDE_EDIT_TOOLS:
                store.event(con, app, kind, "claude", "edit",
                            {"file": _rel(root, target), "tool": tool, "session": session}, span)
        else:  # Stop, SubagentStop, ...
            store.beat(con, app, kind)
            if ev in ("Stop", "SubagentStop") and data.get("transcript_path"):
                _claude_tokens(con, app, kind, data["transcript_path"])
    store.maybe_backup()


# ------------------------------------------------------------- Antigravity

def _agy_attended(data: dict) -> tuple[bool, dict]:
    product = tokens.agy_product(data.get("transcriptPath") or "")
    info = {"product": product or None}
    # Automation that runs `agy` (schedulers, bots) marks itself with OVERWATCH_AGENT=1
    # or one of the user's own `agent_env` variables.
    if any(os.environ.get(k) for k in config.agent_env() if k not in ("CLAUDECODE", "AI_AGENT")):
        return False, info
    if product in ("antigravity", "antigravity-ide"):  # desktop app / IDE: a person
        return True, info
    tty = tokens.agy_interactive()  # CLI: interactive terminal vs. `agy -p` / daemon
    info["tty"] = tty
    return (tty is not False), info


def _agy_app_dir(data: dict) -> str:
    return data.get("cwd") or next(iter(data.get("workspacePaths") or []), "") or os.getcwd()


def agy(stdin=None) -> None:
    """Handles every Antigravity hook event. Always prints `{}` (the contract
    requires a JSON object on stdout); the caller does that even on errors."""
    data = json.load(stdin or sys.stdin)
    if not isinstance(data, dict):
        return
    ev = data.get("hookEventName", "")
    conv = str(data.get("conversationId") or "")[:64]
    human_session, info = _agy_attended(data)
    kind = "dev" if human_session else "agent"

    target = _agy_app_dir(data)
    call = data.get("toolCall") or {}
    tool = call.get("name") or ""
    args = call.get("args") or {}
    if ev in ("PreToolUse", "PostToolUse"):
        _note_agent_browser(tool)
    edit_path = None
    if ev == "PostToolUse" and tool in AGY_EDIT_TOOLS and isinstance(args, dict):
        edit_path = next((args[k] for k in AGY_PATH_ARGS if isinstance(args.get(k), str) and args[k]), None)
        if edit_path:
            target = edit_path
    hit = config.find_app(target)
    if not hit:
        return
    root, app, cfg = hit
    turn_key = f"agy:turn:{conv}"

    with store.Tx() as con:
        if ev == "PreInvocation":
            # Antigravity has no prompt event: the first model call after a
            # Stop (or in a new conversation) is a new message from the user.
            if store.kv_get(con, turn_key) != "open":
                store.kv_set(con, turn_key, "open")
                span = store.beat(con, app, kind, human=human_session)
                detail = {"tool": "antigravity", "session": conv, "model": data.get("modelName"),
                          "chars": len(str(data.get("lastUserInput") or "")), **info}
                if cfg.get("log_prompts", True):
                    detail["text"] = str(data.get("lastUserInput") or "")[:1000]
                store.event(con, app, kind, "agy", "prompt", detail, span)
            else:
                store.beat(con, app, kind)
        elif ev == "PostToolUse":
            span = store.beat(con, app, kind)
            if edit_path:
                store.event(con, app, kind, "agy", "edit",
                            {"file": _rel(root, edit_path), "tool": tool, "session": conv}, span)
        elif ev == "Stop":
            store.beat(con, app, kind)
            store.kv_set(con, turn_key, None)
            db = tokens.agy_db_path(conv, data.get("transcriptPath") or "") if conv else None
            if db:
                for r in tokens.read_agy(db):
                    r["session"] = conv
                    store.add_tokens(con, app, kind, "antigravity", r)
        else:  # SessionStart, PostInvocation, ...
            store.beat(con, app, kind)
    store.maybe_backup()


# --------------------------------------------------------------------- git

def _git(*args: str, cwd: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=20).stdout


def git_commit(cwd: str | None = None) -> None:
    cwd = cwd or os.getcwd()
    hit = config.find_app(cwd)
    if not hit:
        return
    root, app, _ = hit
    head = _git("log", "-1", "--format=%H%x00%s%x00%an", cwd=cwd).strip().split("\x00")
    if len(head) < 3:
        return
    files, plus, minus = [], 0, 0
    for line in _git("show", "--numstat", "--format=", "HEAD", cwd=cwd).splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        a, d, f = parts
        plus += int(a) if a.isdigit() else 0
        minus += int(d) if d.isdigit() else 0
        files.append(f)
    branch = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd).strip()
    in_claude = bool(os.environ.get("CLAUDECODE"))
    kind = "dev"
    if in_claude and not _claude_attended()[0]:
        kind = "agent"
    detail = {"hash": head[0][:12], "subject": head[1][:200], "author": head[2][:60],
              "branch": branch, "files": files[:60], "n_files": len(files),
              "insertions": plus, "deletions": minus, "by": "claude" if in_claude else "git"}
    with store.Tx() as con:
        # A commit continues your current dev time but doesn't start any by
        # itself: daemons and agents commit too.
        span = store.beat(con, app, kind)
        store.event(con, app, kind, "git", "commit", detail, span)
    store.maybe_backup()

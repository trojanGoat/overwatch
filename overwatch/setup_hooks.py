"""Install overwatch's global agent hooks (Claude Code, Antigravity) on this machine.

Merges into the existing config files without touching other entries, keeps a
timestamped backup next to each file, and is safe to run again.
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
BIN = HOME / "bin" / "overwatch"
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
AGY_HOOKS = Path.home() / ".gemini" / "config" / "hooks.json"

CLAUDE_CMD = f"{BIN} hook claude 2>/dev/null || true"
# Before an agent's browser tool runs: lets overwatch credit the tab it opens to the
# agent. Prints nothing, so Claude's permission decision is untouched.
BROWSER_TOOLS = "mcp__.*([Pp]laywright|[Cc]hrome|[Bb]rowser|[Pp]uppeteer).*"
# Antigravity needs a JSON object on stdout even if overwatch itself is broken.
AGY_CMD = f"{BIN} hook agy 2>/dev/null || echo '{{}}'"


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text().strip()
    return json.loads(text) if text else {}


def _save(path: Path, data: dict, dry_run: bool) -> str:
    new = json.dumps(data, indent=2) + "\n"
    if path.exists() and path.read_text() == new:
        return f"{path}: already set up"
    if dry_run:
        return f"{path}: would write\n{new}"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
        note = f" (backup: {backup.name})"
    else:
        note = ""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(new)
    tmp.replace(path)
    return f"{path}: updated{note}"


def claude(dry_run: bool = False) -> str:
    data = _load(CLAUDE_SETTINGS)
    hooks = data.setdefault("hooks", {})
    entry = {"type": "command", "command": CLAUDE_CMD, "timeout": 10}
    for event, matcher in (("UserPromptSubmit", None), ("PostToolUse", "*"), ("Stop", None),
                           ("SubagentStop", None), ("PreToolUse", BROWSER_TOOLS)):
        groups = hooks.setdefault(event, [])
        if any("overwatch hook claude" in h.get("command", "")
               for g in groups for h in g.get("hooks", [])):
            continue
        group = {"hooks": [entry]}
        if matcher:
            group = {"matcher": matcher, **group}
        groups.append(group)
    return _save(CLAUDE_SETTINGS, data, dry_run)


def antigravity(dry_run: bool = False) -> str:
    data = _load(AGY_HOOKS)
    handler = {"type": "command", "command": AGY_CMD, "timeout": 10}
    data["overwatch"] = {
        "SessionStart": [handler],
        "PreInvocation": [handler],
        "PostToolUse": [{"matcher": "*", "hooks": [handler]}],
        "Stop": [handler],
    }
    return _save(AGY_HOOKS, data, dry_run)

"""Settings.

Per app: the nearest `.overwatch.toml` above a path names the app.

Per user: `config.toml` in the user's config folder (`$OVERWATCH_CONFIG`, else
`$XDG_CONFIG_HOME/overwatch/config.toml`, else `~/.config/overwatch/config.toml`).
It is written by `overwatch init` and holds every path overwatch uses:

    data_dir      = "<folder for the local database>"        # required
    backup_dir    = "<folder to mirror into>"                # optional
    require_mount = "<mount point that must be live>"        # optional
    agent_env     = ["MY_SCHEDULER_FLAG"]                    # optional: env vars that mean "an agent runs this"

There are no built-in paths. Until `data_dir` is set (or `$OVERWATCH_DB` points
at a database), overwatch records nothing and the apps run as if it weren't there.
"""
from __future__ import annotations

import functools
import os
import re
import tomllib
from pathlib import Path

MARKER = ".overwatch.toml"
# Environment variables that mean "this process is run by an agent". Generic ones only;
# users add their own automation's variables with `agent_env` in config.toml.
AGENT_ENV = ("CLAUDECODE", "AI_AGENT", "OVERWATCH_AGENT")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def config_file() -> Path:
    env = os.environ.get("OVERWATCH_CONFIG")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "overwatch" / "config.toml"


_cache: dict = {}


def settings() -> dict:
    """The user's config.toml as a dict ({} if missing or unreadable). Re-read when it changes."""
    f = config_file()
    try:
        key = (str(f), f.stat().st_mtime_ns)
    except OSError:
        return {}
    if _cache.get("key") != key:
        try:
            data = tomllib.loads(f.read_text())
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            data = {}
        _cache.update(key=key, data=data if isinstance(data, dict) else {})
    return _cache["data"]


def path_setting(name: str) -> Path | None:
    v = settings().get(name)
    return Path(v).expanduser() if isinstance(v, str) and v.strip() else None


def agent_env() -> tuple[str, ...]:
    extra = settings().get("agent_env") or []
    if not isinstance(extra, list):
        extra = []
    return AGENT_ENV + tuple(e for e in extra if isinstance(e, str) and _ENV_NAME.match(e) and e not in AGENT_ENV)


@functools.lru_cache(maxsize=256)
def _find(start: str) -> tuple[str, str, dict] | None:
    p = Path(start).resolve()
    if p.is_file() or not p.exists():
        p = p.parent
    for d in (p, *p.parents):
        f = d / MARKER
        if f.is_file():
            try:
                cfg = tomllib.loads(f.read_text())
            except (OSError, tomllib.TOMLDecodeError):
                cfg = {}
            return str(d), str(cfg.get("app") or d.name), cfg
    return None


def find_app(path: str | Path) -> tuple[Path, str, dict] | None:
    """(repo root, app name, settings) for the app containing `path`, or None."""
    hit = _find(str(path))
    return (Path(hit[0]), hit[1], hit[2]) if hit else None


def app_name(path: str | Path | None = None, default: str | None = None) -> str:
    hit = find_app(path or Path.cwd())
    return hit[1] if hit else (default or Path(path or Path.cwd()).resolve().name)

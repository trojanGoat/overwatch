"""overwatch - how much time you spend using vs. servicing your apps.

  overwatch init --data DIR [--backup DIR] [--require-mount DIR] [--agent-env NAME]
                                            choose where overwatch keeps its data (required first)
  overwatch where                           where the checkout, docs, config and data are
  overwatch report [APP] [--since 30d] [--by day|week|month]
  overwatch log [APP] [--since 7d]          sessions, with what happened in each
  overwatch ui [APP] [--since 30d] [--agents]   which controls get used most
  overwatch tokens [APP] [--since 30d] [--by day|week|month]   token usage per app, tool, model
  overwatch install REPO [--app NAME]       track a repo + vendor the runtime into it
  overwatch upgrade REPO|--all [--to vX.Y.Z]   pull a newer release into app repo(s)
  overwatch outdated                        which app repos are behind the latest release
  overwatch status                          tracked apps and where the data lives
  overwatch export [--since all] > backup.jsonl
  overwatch backup                          copy new data to the backup folder, pull in other machines
  overwatch restore                         rebuild this machine's data from the backup
  overwatch setup-hooks [--claude] [--agy] [--dry-run]   install the global agent hooks
  overwatch hook claude|agy|git-commit      (called by the hooks, not by you)
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import config, redact, report, store, vendor

HOME = Path(__file__).resolve().parent.parent
BIN = HOME / "bin" / "overwatch"
HOOK_MARK = "# overwatch:post-commit"
HOOK_BLOCK = f"""{HOOK_MARK} (logs the commit; never blocks it)
"{BIN}" hook git-commit >/dev/null 2>&1 || true
"""


def _hooks_dir(repo: Path) -> Path:
    custom = subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath"],
                            capture_output=True, text=True).stdout.strip()
    if custom:
        return (repo / custom).resolve()
    gitdir = subprocess.run(["git", "-C", str(repo), "rev-parse", "--git-common-dir"],
                            capture_output=True, text=True, check=True).stdout.strip()
    return (repo / gitdir / "hooks").resolve()


def install_git_hook(repo: Path) -> str:
    hook = _hooks_dir(repo) / "post-commit"
    if hook.exists():
        text = hook.read_text()
        if HOOK_MARK in text:
            return f"git hook already present: {hook}"
        hook.write_text(text.rstrip("\n") + "\n\n" + HOOK_BLOCK)
        return f"git hook appended to existing {hook}"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\n" + HOOK_BLOCK)
    hook.chmod(0o755)
    return f"git hook created: {hook}"


def cmd_install(a) -> None:
    repo = Path(a.repo).resolve()
    if not (repo / ".git").exists():
        sys.exit(f"{repo} is not a git repo root")
    marker = repo / config.MARKER
    if marker.exists():
        print(f"{marker.name} already present ({config.app_name(repo)})")
    else:
        name = a.app or repo.name.replace("_", "-")
        marker.write_text(f'# overwatch: time tracking for this app (see {HOME}/README.md)\n'
                          f'app = "{name}"\n'
                          '# log_prompts = false   # keep Claude prompt text out of the log\n')
        print(f"wrote {marker} (app = {name})")
    print(install_git_hook(repo))
    if not a.no_vendor:
        try:
            print(vendor.vendor(repo, a.to))
        except vendor.VendorError as e:
            sys.exit(f"vendoring failed: {e}")
    print("\nNext, wire the web server (see README.md > Adding an app, step 2) and add to the page:\n"
          '  <script src="/__overwatch/ow.js" defer></script>\n'
          "then commit .overwatch.toml and overwatch/ in that repo and restart the app.")


def cmd_upgrade(a) -> None:
    repos = vendor.registered() if a.all else [Path(a.repo or ".").resolve()]
    if not repos:
        sys.exit("no repos registered yet (overwatch install REPO)")
    failed = False
    for repo in repos:
        if a.all and vendor.installed(repo) is None:
            print(f"{repo.name}: skipped (not vendored)")
            continue
        try:
            print(vendor.vendor(repo, a.to, force=a.force))
        except vendor.VendorError as e:
            failed = True
            print(f"{repo.name}: {e}")
    if failed:
        sys.exit(1)
    print("Review and commit the change in each repo, then restart its app.")


def cmd_status(_a) -> None:
    con = store.connect()
    from . import __version__
    print(f"overwatch {__version__} at {HOME}")
    print(f"database: {store.db_path()}  (machine: {store.MACHINE})")
    from . import backup
    print(backup.status())
    for r in con.execute("SELECT app, count(*) n, min(start) a, max(end) b FROM spans GROUP BY app ORDER BY b DESC"):
        print(f"  {r['app']:<24} {r['n']:>5} spans  last activity "
              f"{report.datetime.fromtimestamp(r['b']).strftime('%Y-%m-%d %H:%M')}")
    con.close()


def _toml_str(v: str) -> str:
    import json
    return json.dumps(v)        # a TOML basic string for any path


def cmd_init(a) -> None:
    """Write the user's own paths into config.toml. Keeps settings it isn't given."""
    f = config.config_file()
    cur = dict(config.settings())
    for key, val in (("data_dir", a.data), ("backup_dir", a.backup), ("require_mount", a.require_mount)):
        if val is not None:
            cur[key] = str(Path(val).expanduser().resolve()) if val else ""
    if a.no_backup:
        cur.pop("backup_dir", None)
        cur.pop("require_mount", None)
    if a.agent_env:
        cur["agent_env"] = sorted(set(cur.get("agent_env") or []) | set(a.agent_env))
    if not cur.get("data_dir"):
        sys.exit("Choose where overwatch keeps its database, e.g.\n"
                 "  overwatch init --data <folder on a local disk>\n"
                 "Optionally mirror it to a synced or backed-up folder:\n"
                 "  overwatch init --data <folder> --backup <folder> [--require-mount <mount point>]")
    cur["cli"] = str(BIN)
    lines = ["# overwatch settings (written by `overwatch init`). Paths are yours; nothing is built in."]
    for key in ("data_dir", "backup_dir", "require_mount", "cli"):
        if cur.get(key):
            lines.append(f"{key} = {_toml_str(cur[key])}")
    if cur.get("agent_env"):
        lines.append("agent_env = [" + ", ".join(_toml_str(e) for e in cur["agent_env"]) + "]")
    for key, val in cur.items():   # anything else the user added by hand
        if key not in ("data_dir", "backup_dir", "require_mount", "cli", "agent_env") and isinstance(val, (str, bool, int)):
            lines.append(f"{key} = {_toml_str(val) if isinstance(val, str) else str(val).lower()}")
    f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write("\n".join(lines) + "\n")
    tmp.replace(f)
    Path(cur["data_dir"]).expanduser().mkdir(mode=0o700, parents=True, exist_ok=True)
    print(f"wrote {f}")
    print("\n".join("  " + l for l in lines[1:]))


def cmd_where(_a) -> None:
    from . import __version__
    print(f"checkout:  {HOME}   (overwatch {__version__})")
    print(f"docs:      {HOME / 'README.md'}")
    print(f"           {HOME / 'AGENTS.md'}   (instructions for coding agents)")
    print(f"config:    {config.config_file()}" + ("" if config.config_file().exists() else "   (missing: run `overwatch init`)"))
    try:
        print(f"database:  {store.db_path()}")
    except store.NotConfigured:
        print("database:  (not chosen yet: run `overwatch init --data <folder>`)")


def main(argv=None) -> None:
    try:
        _main(argv)
    except store.NotConfigured as e:
        sys.exit(str(e))


def _main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="overwatch", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("report", help="time totals per app")
    r.add_argument("app", nargs="?")
    r.add_argument("--since", default="30d", help="30d, 12h, 4w, 6m, today, all, or 2026-11-01")
    r.add_argument("--by", choices=["day", "week", "month"])
    r.add_argument("--machine")

    lg = sub.add_parser("log", help="sessions and what happened in each")
    lg.add_argument("app", nargs="?")
    lg.add_argument("--since", default="7d")
    lg.add_argument("--machine")

    uu = sub.add_parser("ui", help="which controls get used most")
    uu.add_argument("app", nargs="?")
    uu.add_argument("--since", default="30d")
    uu.add_argument("--machine")
    uu.add_argument("--agents", action="store_true", help="what agents operating the apps used")

    t = sub.add_parser("tokens", help="token usage per app, tool and model")
    t.add_argument("app", nargs="?")
    t.add_argument("--since", default="30d")
    t.add_argument("--by", choices=["day", "week", "month"])
    t.add_argument("--machine")

    b = sub.add_parser("backup", help="copy new data to the backup folder, pull other machines'")
    b.add_argument("--quiet", action="store_true")
    sub.add_parser("restore", help="rebuild this machine's data from the backup")

    sh = sub.add_parser("setup-hooks", help="install global Claude Code / Antigravity hooks")
    sh.add_argument("--claude", action="store_true", help="only Claude Code")
    sh.add_argument("--agy", action="store_true", help="only Antigravity")
    sh.add_argument("--dry-run", action="store_true", help="show what would be written")

    i = sub.add_parser("install", help="track a repo")
    i.add_argument("repo")
    i.add_argument("--app", help="app name (default: folder name)")
    i.add_argument("--to", help="release to vendor (default: latest)")
    i.add_argument("--no-vendor", action="store_true", help="only track dev time; don't copy the runtime in")

    u = sub.add_parser("upgrade", help="pull a newer release into app repo(s)")
    u.add_argument("repo", nargs="?")
    u.add_argument("--all", action="store_true", help="every registered repo")
    u.add_argument("--to", help="release (default: latest)")
    u.add_argument("--force", action="store_true", help="overwrite local edits in the vendored copy")

    sub.add_parser("outdated", help="app repos behind the latest release")

    sub.add_parser("status", help="tracked apps and database location")

    e = sub.add_parser("export", help="dump everything as JSON lines")
    e.add_argument("--since", default="all")

    ini = sub.add_parser("init", help="choose where overwatch keeps its data (run this first)")
    ini.add_argument("--data", help="folder for the local database (a local disk, not a synced folder)")
    ini.add_argument("--backup", help="folder to mirror the data into (e.g. inside a synced drive)")
    ini.add_argument("--require-mount", help="only back up while this mount point is live")
    ini.add_argument("--no-backup", action="store_true", help="remove the backup settings")
    ini.add_argument("--agent-env", action="append", metavar="NAME",
                     help="an environment variable your own automation sets; processes with it count as agents")
    sub.add_parser("where", help="where the checkout, docs, config and data are")

    h = sub.add_parser("hook")
    h.add_argument("which", choices=["claude", "agy", "git-commit"])

    a = p.parse_args(argv)
    if a.cmd == "hook":
        # Hooks must never fail loudly: a broken tracker can't block work.
        try:
            from . import hooks
            {"claude": hooks.claude, "agy": hooks.agy, "git-commit": hooks.git_commit}[a.which]()
        except Exception as exc:  # noqa: BLE001
            try:
                if not isinstance(exc, store.NotConfigured):   # not set up yet: nothing to report
                    log = store.db_path().parent / "hook-errors.log"
                    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    with os.fdopen(fd, "a") as f:   # the error type and message only: never the payload
                        f.write(f"{report.datetime.now().isoformat()} {a.which}: {type(exc).__name__}: "
                                f"{redact.text(str(exc))[:300]}\n")
            except Exception:  # noqa: BLE001
                pass
        finally:
            if a.which == "agy":  # Antigravity requires a JSON object on stdout
                print("{}", flush=True)
        return
    if a.cmd not in ("init", "where", None):
        store.db_path()     # raises NotConfigured with the "run overwatch init" message
    if a.cmd in ("report", "log", "tokens", "ui"):
        try:  # include the latest from other machines; never block a report on the backup
            from . import backup
            backup.sync(auto=True)
        except Exception:  # noqa: BLE001
            pass
    if a.cmd == "backup":
        from . import backup
        msg = backup.sync()
        if not a.quiet:
            print(msg)
    elif a.cmd == "restore":
        from . import backup
        print(backup.restore())
    elif a.cmd == "ui":
        print(report.ui(a.since, a.app, a.machine, a.agents))
    elif a.cmd == "tokens":
        print(report.tokens(a.since, a.app, a.by, a.machine))
    elif a.cmd == "setup-hooks":
        from . import setup_hooks
        both = not (a.claude or a.agy)
        if a.claude or both:
            print(setup_hooks.claude(a.dry_run))
        if a.agy or both:
            print(setup_hooks.antigravity(a.dry_run))
    elif a.cmd == "report":
        print(report.summary(a.since, a.app, a.by, a.machine))
    elif a.cmd == "log":
        print(report.log(a.app, a.since, a.machine))
    elif a.cmd == "install":
        cmd_install(a)
    elif a.cmd == "upgrade":
        cmd_upgrade(a)
    elif a.cmd == "outdated":
        print(vendor.outdated_report())
    elif a.cmd == "status":
        cmd_status(a)
    elif a.cmd == "init":
        cmd_init(a)
    elif a.cmd == "where":
        cmd_where(a)
    elif a.cmd == "export":
        for line in report.export(a.since):
            print(line)
    else:
        p.print_help()


if __name__ == "__main__":
    main()

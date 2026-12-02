"""Shipping the runtime library into app repos, and upgrading it there.

Each app repo gets its own copy of the small runtime part of overwatch (what
its web server imports) in `<repo>/overwatch/`, committed with the app. Copies
come only from tagged releases of this repo, so work in progress here never
leaks into an app, and an app only changes when someone runs `upgrade` on it.

The CLI and the hooks are not vendored: they always run from this checkout.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import io
from pathlib import Path

from . import store

HOME = Path(__file__).resolve().parent.parent
RUNTIME_FILES = [
    "overwatch/__init__.py",
    "overwatch/activity.py",
    "overwatch/bridge.py",
    "overwatch/config.py",
    "overwatch/jobs.py",
    "overwatch/redact.py",
    "overwatch/store.py",
    "overwatch/web.py",
    "overwatch/static/ow.js",
    "overwatch/node/index.mjs",
]
MANIFEST = ".vendored.json"
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


class VendorError(Exception):
    pass


def _git(*args: str, cwd: Path | None = None, binary: bool = False):
    r = subprocess.run(["git", *args], cwd=cwd or HOME, capture_output=True, text=not binary)
    if r.returncode != 0:
        err = r.stderr if not binary else r.stderr.decode(errors="replace")
        raise VendorError(f"git {' '.join(args)}: {err.strip()}")
    return r.stdout


def releases() -> list[str]:
    tags = [t for t in _git("tag", "--list", "v*").split() if TAG_RE.match(t)]
    return sorted(tags, key=lambda t: tuple(int(x) for x in TAG_RE.match(t).groups()))


def latest() -> str:
    tags = releases()
    if not tags:
        raise VendorError(f"no release tags in {HOME} yet (see AGENTS.md > Releasing)")
    return tags[-1]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_release(tag: str) -> dict[str, bytes]:
    if tag not in releases():
        raise VendorError(f"unknown release {tag!r}; have: {', '.join(releases()) or 'none'}")
    blob = _git("archive", "--format=tar", tag, "--", *RUNTIME_FILES, binary=True)
    out = {}
    with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
        for m in tar.getmembers():
            if m.isfile():
                out[m.name] = tar.extractfile(m).read()
    missing = set(RUNTIME_FILES) - set(out)
    if missing:
        raise VendorError(f"release {tag} lacks {sorted(missing)}")
    return out


def installed(repo: Path) -> dict | None:
    f = repo / "overwatch" / MANIFEST
    if not f.exists():
        return None
    return json.loads(f.read_text())


def local_edits(repo: Path) -> list[str]:
    """Vendored files that were changed in the app repo since they were copied."""
    man = installed(repo)
    if not man:
        return []
    changed = []
    for rel, sha in man["files"].items():
        p = repo / rel
        if not p.exists() or _sha(p.read_bytes()) != sha:
            changed.append(rel)
    return changed


def vendor(repo: Path, tag: str | None = None, force: bool = False) -> str:
    """Copy release `tag` (default: latest) into repo/overwatch/. Returns a summary."""
    repo = repo.resolve()
    tag = tag or latest()
    target = repo / "overwatch"
    man = installed(repo)
    if target.exists() and man is None:
        raise VendorError(f"{target} exists and wasn't put there by overwatch; not touching it")
    if man and not force:
        edits = local_edits(repo)
        if edits:
            raise VendorError("local edits in the vendored copy (upstream them to "
                              f"{HOME}, then use --force): {', '.join(edits)}")
    files = _read_release(tag)
    before = man["version"] if man else None
    if target.exists():
        for rel in (man or {}).get("files", {}):
            (repo / rel).unlink(missing_ok=True)
    for rel, data in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (target / MANIFEST).write_text(json.dumps({
        "version": tag,
        "note": "Vendored by overwatch. Do not edit here: change it upstream and run `overwatch upgrade`.",
        "files": {rel: _sha(data) for rel, data in sorted(files.items())},
    }, indent=2) + "\n")
    (target / "README.md").write_text(
        f"# overwatch (vendored, {tag})\n\n"
        "Copy of the overwatch runtime. Don't edit these files here; change them in the\n"
        "overwatch checkout, release, then in this repo run:\n\n"
        "    overwatch upgrade .\n\n"
        "`overwatch where` prints where the checkout and its docs are on this machine.\n")
    (target / ".gitignore").write_text("__pycache__/\n")
    register(repo)
    if before == tag:
        return f"{repo.name}: already at {tag}" + (" (re-copied)" if force else "")
    return f"{repo.name}: {before or 'none'} -> {tag}"


# ----------------------------------------------------------------- registry

def _registry_path() -> Path:
    return store.db_path().parent / "repos.json"


def registered() -> list[Path]:
    f = _registry_path()
    if not f.exists():
        return []
    return [Path(p) for p in json.loads(f.read_text())]


def register(repo: Path) -> None:
    f = _registry_path()
    f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    repos = {str(p) for p in registered()} | {str(repo.resolve())}
    f.write_text(json.dumps(sorted(repos), indent=2) + "\n")
    os.chmod(f, 0o600)


def outdated_report() -> str:
    tag = latest() if releases() else None
    lines = [f"latest release: {tag or 'none'}  ({HOME})"]
    for repo in registered():
        man = installed(repo) if repo.exists() else None
        if man is None:
            state = "missing" if not repo.exists() else "not vendored"
        else:
            state = man["version"] + ("" if man["version"] == tag else f"  -> {tag} available")
            if local_edits(repo):
                state += "  (local edits!)"
        lines.append(f"  {repo}: {state}")
    return "\n".join(lines)

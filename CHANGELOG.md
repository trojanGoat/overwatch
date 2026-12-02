# Changelog

## v0.8.0 - 2026-12-02
Security and privacy audit.
- **No built-in paths.** `overwatch init --data <folder> [--backup <folder>] [--require-mount <dir>]
  [--agent-env NAME]` writes the user's own locations to `config.toml` (`$OVERWATCH_CONFIG`, else
  `$XDG_CONFIG_HOME/overwatch/`, else `~/.config/overwatch/`). Until then nothing is recorded, apps run
  normally and hooks stay silent; other commands say to run `init`. `overwatch where` shows the checkout,
  docs, config and database.
  Upgrading: run `overwatch init --data <the folder you use now>` first. Older vendored runtimes keep
  writing to `~/.local/share/overwatch`, so keep that as `data_dir` until every app is upgraded.
- Vendored files no longer contain this checkout's path (`.vendored.json` has no `source`; the vendored
  README names no path). App servers find the CLI through `cli` in config.toml, else PATH.
- Agent environment variables beyond the generic ones (`CLAUDECODE`, `AI_AGENT`, `OVERWATCH_AGENT`) come
  from `agent_env` in config.toml, for Python, Antigravity hooks and the Node adapter alike.
- Every event is scrubbed before it's stored (`overwatch/redact.py`, a new runtime file): API keys,
  tokens, passwords, private keys, URL credentials -> `[secret]`, email addresses -> `[email]`.
- Text typed into free-text fields is no longer stored, only its length (`[21 chars]`). Choices,
  numbers, sliders etc. keep their values.
- Request logs keep query parameter names only, never values.
- Edits outside the repo are stored by file name only, never as absolute paths.
- Beats posted by other websites are refused (`Sec-Fetch-Site: cross-site`, or a foreign `Origin`).
- Database, backup files, config and hook log are created private (600 / folders 700). The hook error
  log stores the error type and a scrubbed message only.
- Docs and tests contain no personal paths, names or hosts. `tests/test_security.py` covers the above
  and checks every tracked file for home paths, mounts, private IPs, emails and this machine's user and
  host names. `.gitignore` covers data, config and key files.

## v0.7.0 - 2026-12-02
- Node / Vite apps: `overwatch/node/index.mjs` (no npm dependencies) with a Vite plugin `overwatchVite()`
  that serves `ow.js` and beats and injects the snippet while serving (never into builds), Connect/Express
  `middleware()`, `wrapHandler()` for `http.createServer`, `job()` / `startJob()`, `currentActor()` and
  `note()`. Same human/agent/system rules as the Python adapters.
- `overwatch/bridge.py`: the helper the Node adapter starts (`python3 -m overwatch.bridge`) and writes
  JSON lines to, so there is still one writer. Without Python the Node app runs untracked.
- Requests passed through a Node proxy carry `X-Overwatch-Actor`, so the backend's jobs know who asked.
- `jobs.record_start()` / `record_finish()` (used by `job()` and the bridge); `web.ingest_beat()` returns
  the tab's actor.

## v0.6.0 - 2026-12-01
- UI use: drags on knobs, faders, sliders, timelines and canvases; clicks on custom controls (cards, divs
  with a pointer cursor, `aria-label`/`title`/id), not just buttons and links; typing in editable areas
  (that you typed, never the text). Name a control with `data-ow="..."`.
- Repeats of the same control within 3 s are sent as one action with a count (`n`).
- `overwatch ui [APP] [--since] [--agents]`: which controls get used most, with common values.
- `log` shows "dragged:" and "typed in:" per session.
- New browser action types `drag` and `typed` (older readers just ignore them).
- Backup files are now weekly: `<machine>/<YYYY>-W<ww>.jsonl` (ISO week), one for every week from the
  machine's first record, empty if nothing happened. Older monthly files are still read.
- Import keeps the longest copy of a span, whatever order the files are read in.
- Fix: buffered hardware counts are written to the database they were noted for, even if the flush happens
  after the process switched databases (also fixes an intermittent test failure).
- Fix: a database set with `OVERWATCH_DB` is never synced to the real backup unless `OVERWATCH_BACKUP_DIR` is
  set as well; reports skip their pre-report sync under `OVERWATCH_NO_AUTO_BACKUP=1`.
- Tests default every module to a temporary database.

## v0.5.0 - 2026-12-01
- Input activity counts, never keys or notes: key presses, clicks, touches, mouse seconds, scrolls, game
  controllers and Web MIDI in app pages (`ow.js`), and hardware the server talks to (`activity.note()`).
  Shown per session in `log` and per app in `report`; included in backups.
- Characters typed per prompt to Claude Code / Antigravity.
- `report` footer: your / agents / system totals with each minute counted once across apps.
- `ow.js` is revalidated on every page load (ETag, 304), so app upgrades take effect immediately.
- Durations round to the nearest minute; input counts are exact.
- Fix: buffered hardware counts could stop flushing after the clock jumped backwards.
- `tests/test_workday.py`: a full simulated day across three apps.
- Schema v4 (additive): `activity`.

## v0.4.0 - 2026-12-01
- Time by who is doing it: you (using / servicing), agents (servicing / operating the app), system (jobs),
  plus "open idle" for pages that are open but untouched (not your time).
- `overwatch.jobs.job()`: context manager / decorator for the app's own work, with duration, ok/failed,
  and who started it (the request's human/agent/system, or an agent's process).
- Agent-operated apps: tabs opened right after an agent's browser tool are the agent's;
  `navigator.webdriver` browsers too; `X-Overwatch-Actor` header for API callers. Script/daemon
  requests are logged as system, at most once every 10 minutes per endpoint.
- `ow.js`: `data-idle` minutes per page (dashboards); audio only counts within 30 min of input; first
  beat after 5 s.
- Reports: columns per actor, job lines in `log`.

## v0.3.0 - 2026-12-01
- Backup to a folder (e.g. inside a synced drive) as add-only JSON lines per machine and month. Runs in
  the background at most every 10 min, started by hooks and app pages. While the drive is unmounted, data
  waits locally and goes over once it's back.
- Reports pull in every machine's data from the backup first (`--machine` filters).
- `overwatch backup`, `overwatch restore`, and backup status in `overwatch status`.
- Settings file `~/.config/overwatch/config.toml`; `OVERWATCH_NO_AUTO_BACKUP=1` turns the background
  backup off.
- Schema v3 (additive): `origin` on spans and events.

## v0.2.0 - 2026-12-01
- Antigravity sessions (CLI, desktop app, IDE): servicing/agent time, prompts, edited files, via
  `overwatch hook agy` in `~/.gemini/config/hooks.json`.
- Token usage per model call for Claude Code (incl. subagents) and Antigravity: `overwatch tokens`, a
  tokens column in `report`, and per-session token lines in `log`.
- `overwatch setup-hooks` installs/merges the global Claude Code and Antigravity hooks, with backups.
- Schema v2 (additive): `tokens` and `kv` tables. v0.1.0 app copies keep working.

## v0.1.0 - 2026-12-01
First release.
- Usage time from the browser (`ow.js`): heartbeats while the page is visible and in use, plus pages, clicks,
  field changes (sensitive fields hidden) and browser-made POST/PUT/PATCH/DELETE requests.
- Server adapters: `patch_handler` (http.server), `OverwatchASGI` (FastAPI/Starlette), `OverwatchWSGI` (Flask).
- Servicing time from Claude Code hooks (attended vs. unattended), edited files, prompts; git post-commit logging.
- CLI: `report`, `log`, `status`, `export`, `install`, `upgrade`, `outdated`.
- App repos carry a vendored, pinned copy of the runtime; upgrades are opt-in per repo.

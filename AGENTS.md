# AGENTS.md: overwatch

Instructions for coding agents. There are two jobs here, so find yours:

- **[A. Adding overwatch to an app](#a-adding-overwatch-to-an-app)**: you're working in some *other* repo
  and were told to add or upgrade overwatch there.
- **[B. Working on overwatch itself](#b-working-on-overwatch-itself)**: you're changing this repo.

What overwatch is: a per-machine log of time spent *using* each app (browser heartbeats) versus *servicing*
it (Claude Code hooks, git commits), plus what happened each time. User docs are in [README.md](README.md).

---

## A. Adding overwatch to an app

0. **Find overwatch and check it's set up.** Run `overwatch where`. It prints the checkout (the upstream,
   with these docs), the user's config file and the database. If `overwatch` isn't on PATH, ask the user
   where their overwatch checkout is and use `<checkout>/bin/overwatch`. Never guess or hard-code a path.
   If it says the database isn't chosen yet, stop and ask the user to run
   `overwatch init --data <folder> [--backup <folder>]` with folders **they** pick. Don't choose for them.

**What goes into an app repo:** `.overwatch.toml` (the app name only), the vendored `overwatch/` folder, the
guarded import and snippet lines. Nothing else. No absolute paths, usernames, hostnames, data or backup
locations, tokens, or anything from the user's config. Those live in the user's `config.toml`, outside every repo.

1. **Install** from the app repo root:
   ```
   overwatch install . --app <short-kebab-name>
   ```
   This writes `.overwatch.toml`, adds a git post-commit hook, and vendors the runtime into `./overwatch/`.
   If `./overwatch/` already exists and isn't ours, the install stops. Ask the user before doing anything else.

2. **Find how the web server runs.** Check the systemd unit in `~/.config/systemd/user/*.service`
   (`ExecStart`, `WorkingDirectory`), then open the server entry point.

3. **Wire it, with one guarded import.** Pick the matching adapter:
   | server | wiring |
   |---|---|
   | `http.server` handler class (`BaseHTTPRequestHandler`/`SimpleHTTPRequestHandler`) | `patch_handler(Handler)` before the server is built |
   | FastAPI / Starlette | `app.add_middleware(OverwatchASGI)` right after `app = FastAPI(...)` |
   | Flask / other WSGI | `app.wsgi_app = OverwatchWSGI(app.wsgi_app)` |
   | Vite | `overwatchVite({ midi })` in `plugins` (serves the routes and injects the snippet: skip step 4) |
   | Node `http.createServer` | `http.createServer(wrapHandler(handler))` |
   | Express / Connect | `app.use(middleware())` before the routes |

   A Node backend that Vite proxies to (`server.proxy`) gets
   `wrapHandler(handler, { serve: false, logRequests: false })`: Vite already logs those requests and forwards
   who made them in `X-Overwatch-Actor`. Node needs `python3` (3.11+) on the service's `PATH`, or
   `OVERWATCH_PYTHON` set; without it overwatch stays off and the app runs normally.

   Always guard it so the app runs even without overwatch (Python):
   ```python
   try:
       from overwatch.web import patch_handler   # or OverwatchASGI / OverwatchWSGI
       patch_handler(Handler)
   except ImportError:
       pass
   ```
   Node (ES modules; top-level await is fine in `vite.config.js` and `.mjs` servers):
   ```js
   let ow = null;
   try { ow = await import('./overwatch/node/index.mjs'); } catch {}   // path relative to this file
   // Vite:  plugins: [ow ? ow.overwatchVite({ midi: true }) : null]
   // http:  http.createServer(ow ? ow.wrapHandler(handler) : handler)
   ```
   `overwatch` must be importable from the repo root. If the server runs as a script in a subfolder
   (`python path/to/server.py`), `sys.path[0]` is that subfolder. Insert the repo root into `sys.path`
   before the import, unless the file already does that.

4. **Add the snippet** to every HTML page the app serves (templates or static files), just before `</body>`:
   ```html
   <script src="/__overwatch/ow.js" defer></script>
   ```
   If the app is served under a path prefix, keep the path consistent with the server's routing.
   `ow.js` derives the beat URL from its own `src`.
   Custom controls (knobs, faders, cards, canvases) are detected automatically. Where the detected name would be
   vague (e.g. `div.card`, or many knobs with no label), add `data-ow="<short name>"` to the control's element.
   Never put user content in `data-ow`.

5. **Count hardware input the server receives** (USB MIDI, hardware panels, controllers, pedals): call
   `activity.note("midi")` (or `"pads"`, `"keys"`, `"other"`) where the app handles each incoming event.
   Guard the import like the others. It's buffered, so calling it per message is fine. Node: `ow.note("midi")`.
   If the page uses Web MIDI, load `ow.js` in `<head>` without `defer` instead (Vite: `overwatchVite({ midi: true })`).

6. **Wrap the app's own work in jobs.** Look for queues, worker threads, renders, schedulers, daemon loops and
   long-running endpoints, and wrap each unit of work:
   ```python
   try:
       from overwatch.jobs import job, current_actor
   except ImportError:
       from contextlib import nullcontext as job
       current_actor = lambda: None
   with job("render pack", detail={"pack": name}):
       ...
   ```
   If work is queued in a request handler and run by a worker thread, capture `who = current_actor()` in the
   handler, store it with the queued item, and use `job(..., trigger=who)` in the worker. Otherwise every job
   looks system-started. Name jobs for what they do ("render pack", not "worker loop").
   Node: `await (ow ? ow.job('render pack', fn, { detail, trigger }) : fn())`; `ow.currentActor()` for queues.
   Add `data-idle="10"` to the snippet on read-mostly dashboards.
   If you (an agent) call this app's API with curl/requests, send `X-Overwatch-Actor: agent`.

7. **Verify**, using a temporary database so you don't pollute the real one:
   - `OVERWATCH_DB=/tmp/ow-check.db` while running the server on a spare port (check `ss -tln` first),
   - `curl -s localhost:<port>/__overwatch/ow.js | head -3` returns the script,
   - `curl -s -XPOST localhost:<port>/__overwatch/beat -d '{"active":true}' -o /dev/null -w '%{http_code}'` returns `204`,
   - `OVERWATCH_DB=/tmp/ow-check.db overwatch log --since 1h` shows a `using` span for the app.
   Then stop that test server.

8. **Finish.** Show the user the diff. Restart the app's systemd service only with their OK, because
   it may be in use. Commit `.overwatch.toml`, `overwatch/` and the wiring only if the user asks.

**Upgrading an app:** `overwatch outdated`, then `overwatch upgrade .` in the app repo. Review the diff
(only `overwatch/` should change), then restart with the user's OK. If it refuses because of local edits,
don't use `--force` until those edits have been moved upstream into this repo.

**Never** edit files inside an app's vendored `overwatch/`. Fix things upstream (part B) and release.

---

## B. Working on overwatch itself

### Layout
```
bin/overwatch            CLI launcher (no install needed; symlinked into ~/.local/bin)
overwatch/
  store.py     *  SQLite schema, spans (time) and events (what happened)
  config.py    *  the app for a path (nearest .overwatch.toml); the user's config.toml (paths, agent_env)
  redact.py    *  scrubs secrets and emails from every event before it's stored
  web.py       *  server adapters: patch_handler (http.server), OverwatchASGI, OverwatchWSGI;
                  classifies each request as human / agent / system
  jobs.py      *  job() for system time; the per-request actor/app context
  activity.py  *  activity.note(): input counts from hardware the server talks to
  bridge.py    *  JSON-lines helper the Node adapter starts; records through web/jobs/activity
  node/index.mjs * Node adapter: Vite plugin, middleware, wrapHandler, job(), note()
  static/ow.js *  browser snippet: heartbeats + clicks/changes/pages
  __init__.py  *  __version__
  hooks.py        Claude Code, Antigravity and git post-commit hook handlers
  tokens.py       token usage readers: Claude transcripts, Antigravity conversation DBs
  backup.py       mirror to the user's backup folder, pull other machines, restore
  setup_hooks.py  merges overwatch into ~/.claude/settings.json and ~/.gemini/config/hooks.json
  report.py       report / log / export
  vendor.py       install/upgrade of the runtime into app repos, release discovery
  cli.py          argparse entry point
tests/            unittest, no third-party deps
```
`*` = **runtime files**: copied into app repos (`vendor.RUNTIME_FILES`). Everything else runs only from
this checkout.

### Compatibility rules (these keep upgrades opt-in)
App repos may run an **older** vendored runtime against the same database as this newer CLI. So:
- **Schema changes must be additive:** new tables, or new nullable columns. Never rename or drop, and never
  change the meaning of existing columns or of `kind`/`type` values. Bump `store.SCHEMA_VERSION`.
- **Readers (`report.py`) must accept rows written by any older runtime.** Missing detail keys are normal.
- **The beat endpoint (`/__overwatch/beat`) must keep accepting the payload of older `ow.js` versions.**
  Browsers can cache the script for up to an hour.
- **The bridge protocol is a contract too:** a vendored `node/index.mjs` always runs against the
  `bridge.py` from the same release, but keep ops additive anyway; unknown ops are ignored.
- **Runtime files may only import the stdlib and each other** (Node: only `node:` built-ins). `web.py`, `store.py` and `config.py` must not
  import `cli`, `report`, `hooks` or `vendor`. Adding a runtime file means adding it to `vendor.RUNTIME_FILES`.
- **Never let overwatch break the host.** Every entry point catches its own errors. Hooks always exit 0.
  `ow.js` never throws into the page.
- **Input is counted, never recorded:** no key identities, notes, coordinates or text from input events.
- **Privacy:** never store password/token/key field values, text typed into fields (only its length),
  request bodies, query-string values (only names), Bash commands, tool arguments other than edited file
  paths (relative to the repo; outside it, the file name only), or model responses. Prompt text is stored
  unless the repo sets `log_prompts = false`. Every event detail goes through `redact.scrub` in
  `store.event`; never write events around it, and add a pattern to `redact.py` (with a test in
  `tests/test_security.py`) when a new kind of secret turns up.
- **No built-in paths, no personal data in this repo.** Code gets every location from the user's
  `config.toml` (`config.settings()`) or an environment variable, never from a literal path; nothing is
  recorded until `overwatch init` has run. Docs and tests use placeholders (`<folder>`, `my-app`,
  `host-a`, `example.com`), never a real username, hostname, home path, mount, IP, email or app of the user's.
  Nothing written into app repos (manifest, vendored README) may contain a path.
  `tests/test_security.py::RepoHygiene` enforces this on every tracked file, using the current machine's
  user and host names; it must pass before any commit.
- **Beats from other websites are refused** (`web.cross_site`): keep that check in every adapter.
- **The backup line format is a contract too.** `<backup_dir>/<machine>/<YYYY>-W<ww>.jsonl` (ISO week; files from before v0.6.0 are
  `<YYYY-MM>.jsonl` and must stay readable), lines
  `{"type","key","machine","span","row"}`. Old files must stay importable forever; only add fields.
  A machine writes only its own folder. Imported rows carry `origin` = their key. Rows with `origin`
  never get a new key, and rows from other machines are never pushed.
- **Tests must never touch the real database, config or backup, or spawn background backups.** Every test
  module sets `OVERWATCH_NO_AUTO_BACKUP=1`, a temporary `OVERWATCH_BACKUP_DIR`, a temporary `OVERWATCH_CONFIG`
  and a temporary default `OVERWATCH_DB` (`SAFE_DB`) before importing overwatch; tearDowns restore `SAFE_DB`, never unset it.
  For manual checks, run with `OVERWATCH_DB=<tmp>`: that database is never pushed to the real backup.
- **Read agent data, never write it.** Antigravity databases are opened read-only.

### Who is acting (human / agent / system)
- Kinds: `use`, `open`, `dev`, `agent`, `agent_use`, `system` (see `store.py`). New kinds are allowed;
  readers show unknown kinds by name (`report.label`).
- Agent-driven tabs: hooks write `agent_browser:last` to kv on any browser tool use (Claude PreToolUse
  and PostToolUse; Antigravity PostToolUse only, because its PreToolUse must return a permission decision and
  overwatch never touches those). `web._tab_actor` assigns each tab once, on its first beat:
  agent if `navigator.webdriver`, or if the browser is on this machine and a browser tool was used in the
  last 2 min. `ow.js` delays its first beat 5 s so that marker exists in time.
- Requests: `X-Overwatch-Actor` header, else browser (Sec-Fetch-Site) = human unless its browser recently
  had an agent tab, else system.

### Agent hook contracts
- **Claude Code** sends snake_case JSON (`hook_event_name`, `session_id`, `transcript_path`, `tool_input`).
  `CLAUDE_CODE_SESSION_ATTENDED` tells attended from unattended.
- **Antigravity** (`agy` CLI, desktop app, IDE) sends camelCase JSON. Every event has `conversationId`,
  `cwd`, `workspacePaths`, `transcriptPath`, `modelName` and `lastUserInput`. Events: `SessionStart`,
  `PreInvocation` (`invocationNum`), `PostToolUse` (`toolCall.name/args`), `Stop` (`terminationReason`).
  There is no prompt event: a new prompt is the first `PreInvocation` after a `Stop`. **Every Antigravity hook
  must print a JSON object to stdout.** `cli.py` prints `{}` in a `finally` for that reason.
  The full contract is embedded in the `agy` binary (search its strings for `# Lifecycle Hooks`). To test
  against real Antigravity without touching global config, put a `.agents/hooks.json` in a scratch project.

### Antigravity token fields
`~/.gemini/<product>/conversations/<conversationId>.db`, table `gen_metadata`, protobuf with no published
schema. Usage block = a message with a request-id string in field 7 and a `sessionID` map in field 8:
`2` input, `3` output (incl. thinking), `5` cache read, `9` thinking, `10` visible output, `1` model id;
the parent message has `19` model slug. Verified 2026-12-01 by matching `agy -p --output-format stream-json`
usage exactly (Claude and Gemini models). If Antigravity changes this, `read_agy` returns nothing rather
than wrong numbers. Re-verify the same way and update `tokens.py` and this note.

### Testing
```
python3 -m unittest discover tests
```
Real runs against `agy` cost the user's quota. Keep them to tiny prompts, and never bypass Antigravity's
permission prompts, or any usage tracking the user runs, to test.
`tests/test_workday.py` simulates a whole day across three apps (you, agents, system, overlapping) on a
fake clock. Update its expectations deliberately when counting rules change. Run it with
`OVERWATCH_TEST_SHOW=1` to see the resulting report.
For changes to `ow.js`, also check it in a real browser. Load it with a fresh query string (`ow.js?v=N`):
your test browser may hold an older copy. against a throwaway server with
`OVERWATCH_DB=<tmp path>`. Don't use the real database for tests.

### Releasing
Only tagged releases reach app repos, so tag only what is tested.
1. Bump `__version__` in `overwatch/__init__.py` (semver: patch = fix, minor = feature, major = breaks the
   compatibility rules above, which should be avoided).
2. Add a section at the top of `CHANGELOG.md`.
3. Run the tests, then commit.
4. `git tag v<version>` (the tag must match `__version__`).
5. `overwatch outdated` lists the app repos that can now upgrade. Don't upgrade them unless asked.

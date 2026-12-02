# overwatch

Logs how much time you spend **using** each of your apps versus **servicing** them, and what you
did each time. One SQLite file per machine. No service of its own, no dependencies (Python 3.11+ stdlib).

This repo is the single source. App repos carry a pinned copy of its small runtime library and only
change when you choose to upgrade them (see [Updates](#updates)).

Time is split by **who** is doing the work:

| report column | who | counts when | how overwatch knows |
|---|---|---|---|
| `you:using` | you | you're operating the app's page | the page is visible and you touched it within its idle limit (2 min by default, adjustable per page). Audio/video counts only if you touched it in the last 30 min |
| `you:servicing` | you | an attended Claude Code / Antigravity session works on the repo | agent hooks |
| `agents:servicing` | agents | unattended agent runs on the repo (`claude -p`, `agy -p`, cron, dispatchers) | agent hooks |
| `agents:operating` | agents | an agent drives the app: an automated browser, or API calls that say they're from an agent | see below |
| `system:jobs` | the app | the app's own work: queued jobs, renders, scheduled tasks | `with job(...)` in the app's code |
| `(open idle)` | nobody | the page is open and visible but nobody is touching it | the page reports "open" every 5 min. **Not** counted as your time |

**How an agent operating your app is told apart from you:**
- When Claude or Antigravity uses a browser tool, new tabs of your apps opened on that machine in the
  next 2 minutes are the agent's. Tabs you already had open stay yours, and other devices (your phone)
  are never affected.
- Browsers that admit to being automated (`navigator.webdriver`) are always agents.
- API calls: a request from a browser on the app's page is yours. A script or service is `system`, unless
  it sends `X-Overwatch-Actor: agent`.
- Jobs record who started them: a click from you, an agent, or the system (schedulers, daemons). A job
  started from your click still counts as system time, so you can see "I clicked once, the app worked
  20 minutes".

**Your input** is counted, never recorded: how many key presses, clicks, touches, scroll steps, seconds of
mouse movement, controller button presses and MIDI notes. Overwatch never stores which key or note.
- In app pages, `ow.js` counts keyboard, mouse, scroll, touch and game controllers. For Web MIDI, it counts
  through the access the page already has, so it never asks for MIDI permission itself. For MIDI apps,
  load the snippet in `<head>` without `defer`.
- Hardware that talks to the app's *server* (USB MIDI gear, a hardware panel, pedals) is counted with one
  line in the app: `activity.note("midi")`. Playing it counts as you using the app, even if you never
  touch the page.
- Typing to agents is counted as characters per prompt. Keystrokes in a terminal aren't seen, because
  that would need a background keylogger-type process.

What happened is logged as well:
- **jobs:** name, start, duration, ok/failed (with the error message), who started it.
- **using:** which parts of the UI you use: pages visited, controls clicked, knobs/faders/sliders/canvases
  dragged, fields changed (password, token and key fields are stored as `[hidden]`), and editable areas typed
  in. For those, only *that* you typed is stored, never the text. Custom controls are picked up on their own:
  anything with a pointer or drag cursor, an id, `aria-label` or `title`. To give one a clearer name, add
  `data-ow="Cutoff knob"`. Quick repeats of the same control (within 3 s) are stored once, with a count.
  Also logged: every POST/PUT/PATCH/DELETE sent to the app, labelled human/agent/system. Requests from scripts
  and daemons are logged at most once every 10 minutes per endpoint, so polling doesn't flood the log.
- **servicing:** your prompts, files edited, and every git commit (subject, files, +/-) from any tool.
- **tokens:** every model call made by Claude Code (including subagents) and Antigravity (CLI, desktop app,
  IDE), with the model, input, cache-read, cache-write, output and thinking tokens. These are read from
  the agents' own local records when each turn ends. Nothing extra is sent anywhere.

## Reading it

```
overwatch report                              # last 30 days, per app
overwatch report --since all --by month
overwatch report my-app --by day --since 2w
overwatch log my-app                          # each session: prompts, files, commits, clicks, changes, tokens
overwatch ui my-app --since 30d               # which controls you use most (--agents: what agents used)
overwatch tokens --since 4w --by week          # token usage per app, tool and model
overwatch status
overwatch export > dump.jsonl                 # everything in the local database, as JSON lines
```

## Where the data lives

Nowhere until you choose. Overwatch has no built-in paths: `overwatch init` writes your choices to
`config.toml` in your config folder (`$XDG_CONFIG_HOME/overwatch/`, normally `~/.config/overwatch/`;
override the file with `OVERWATCH_CONFIG`). Until then it records nothing, and apps run as if it weren't there.

| | where | what |
|---|---|---|
| live database | `<data_dir>/overwatch.db` | always written first; tracking never depends on the backup. Keep it on a local disk (SQLite must not live on a synced or network drive) |
| backup (optional) | `<backup_dir>/<machine>/<YYYY>-W<ww>.jsonl` | plain JSON lines, add-only, one folder per machine, one file per ISO week (Mon-Sun), written even for empty weeks |

```toml
# config.toml, as written by `overwatch init`
data_dir      = "/path/you/chose/overwatch"
backup_dir    = "/path/to/a/synced/folder/overwatch"   # optional
require_mount = "/path/to/the/sync/mount"              # optional: only back up while it's mounted
agent_env     = ["MY_SCHEDULER_FLAG"]                  # optional, see "How time is counted"
cli           = "/path/to/this/checkout/bin/overwatch" # set by init, so app servers can start backups
```

How big it gets: time is stored as one row per session, not per heartbeat; clicks and drags are one row per
action (quick repeats merged); input counts are one small row per 30 s of active use. A typical day is roughly
100 KB, a heavy one around 300 KB, so a year is about 30-100 MB in one local database, and a few MB per weekly
backup file. Reports over a whole year stay fast. Weekly files that are finished never change, so a sync
client uploads each one once.

- Overwatch copies new data to the backup in the background, at most every 10 minutes. Whatever is
  running (a hook, an app page) starts it, so there's no service or timer. `overwatch backup` does it now.
- **If the backup folder is unavailable** (its sync drive isn't mounted), nothing is written. Data waits
  locally and goes over once it's back. With `require_mount`, overwatch checks for a live mount, so it never
  writes into an empty mount-point folder.
- **All machines in one place:** point every machine's `backup_dir` at the same synced folder. `report`, `log`
  and `tokens` first pull in the other machines' folders, so they cover everything. `--machine NAME` shows one.
- **Computer died?** On the replacement, `overwatch init` with the same backup folder, then `overwatch restore`.
- `overwatch status` shows whether the backup is reachable and how much is waiting.
- A database set with `OVERWATCH_DB` (tests, scratch checks) is never backed up to the real folder unless
  `OVERWATCH_BACKUP_DIR` is set too.
- Database, backup files, config and logs are created readable by you only (mode 600, folders 700).

## Privacy

Overwatch keeps a work log, not a recording. What it never stores:
- **Secrets:** every event passes through a scrubber (`overwatch/redact.py`) before it's written. API keys,
  tokens, passwords, private keys, credentials in URLs and email addresses become `[secret]` / `[email]`,
  wherever they appear: prompts, commit subjects, control labels, error messages.
- **What you type:** key and note identities, text typed into fields or editable areas (only how many
  characters), password/token/key field values (`[hidden]`), request bodies, query-string values (only
  parameter names), Bash commands, tool arguments other than edited file paths, model responses.
- **Paths outside the repo:** edited files are stored relative to the repo; anything outside it by name only.
- Prompt text is kept (scrubbed) so `log` can show what you asked for. Set `log_prompts = false` in a repo's
  `.overwatch.toml` to keep only its length.
- App endpoints refuse beats posted by other websites (`Sec-Fetch-Site` / `Origin`), so a page you visit
  can't fake activity in your local apps.

## One-time setup per machine

```
ln -sf "$PWD/bin/overwatch" ~/.local/bin/overwatch     # from the root of your overwatch checkout
overwatch init --data <local folder> [--backup <synced folder>] [--require-mount <mount point>]
overwatch status                                       # the backup should show [available]
```

Then install the global agent hooks. Run this yourself; it changes config that every session uses:

```
overwatch setup-hooks --dry-run      # see what it would write
overwatch setup-hooks                # Claude Code (~/.claude/settings.json) + Antigravity (~/.gemini/config/hooks.json)
```

It merges with what's already there (your other hooks are kept), saves a timestamped `.bak-` copy of
each file first, and is safe to run again. Use `--claude` or `--agy` for just one.

Only repos with a `.overwatch.toml` are logged. A hook call takes about 75 ms (a Stop that reads tokens
takes longer, up to a few hundred ms on long sessions) and never blocks the agent; overwatch errors are
swallowed. Hook errors (type and message only) go to `<data_dir>/hook-errors.log`.

`overwatch where` prints where the checkout, these docs, the config and the database are on this machine.

## Adding an app

The easy way: open Claude Code (or another agent) in the app's repo and say
*"add overwatch to this app: run `overwatch where`, then follow section A of the AGENTS.md it lists"*.

By hand:

**1. Track the repo and vendor the runtime**
```
overwatch install /path/to/repo --app my-app
```
This writes `.overwatch.toml`, adds a git `post-commit` hook (it respects `core.hooksPath` and never blocks
a commit), and copies the latest release of the runtime into `<repo>/overwatch/`. Commit
`.overwatch.toml` and `overwatch/` in the app repo.

**2. Wire the web server.** The repo root must be importable; add `sys.path` if the server runs from a subfolder.

Built-in `http.server`:
```python
try:
    from overwatch.web import patch_handler
    patch_handler(MyRequestHandler)          # before the server starts
except ImportError:
    pass
```
FastAPI / Starlette:
```python
try:
    from overwatch.web import OverwatchASGI
    app.add_middleware(OverwatchASGI)
except ImportError:
    pass
```
Flask / WSGI: `app.wsgi_app = OverwatchWSGI(app.wsgi_app)`.

Node / Vite: the Node adapter (`overwatch/node/index.mjs`, no npm dependencies) records through a small
Python helper it starts itself (`python3 -m overwatch.bridge`; set `OVERWATCH_PYTHON` to pick another
Python 3.11+). Without Python it does nothing and the app runs as usual.
```js
// vite.config.js: serves ow.js + beat and injects the snippet while serving (not into builds)
let overwatchVite = () => null;
try { ({ overwatchVite } = await import('./overwatch/node/index.mjs')); } catch {}
export default defineConfig({ plugins: [overwatchVite({ midi: true })] });   // midi: the page uses Web MIDI

// plain Node http server
let ow = null;
try { ow = await import('../overwatch/node/index.mjs'); } catch {}
http.createServer(ow ? ow.wrapHandler(handler) : handler);
// Express / Connect: app.use(ow.middleware())
```
A backend behind the Vite proxy should use `wrapHandler(handler, { serve: false, logRequests: false })`:
Vite already logs the requests and passes on who made them in `X-Overwatch-Actor`.

**3. Add the snippet to the page(s)**, then restart the app:
```html
<script src="/__overwatch/ow.js" defer></script>
<!-- dashboards you read without touching: allow 10 idle minutes before it stops counting as you -->
<script src="/__overwatch/ow.js" data-idle="10" defer></script>
```

**4. If hardware talks to the server**, count it (cheap: buffered, written every 30 s):
```python
try:
    from overwatch import activity
except ImportError:
    activity = None
...
if activity: activity.note("midi")        # on each incoming note / control change
```

**5. Wrap the app's own work in a job** (queues, renders, schedulers, daemons):
```python
try:
    from overwatch.jobs import job
except ImportError:                       # app still runs without overwatch
    from contextlib import nullcontext as job

with job("render pack", detail={"pack": name}):
    render(name)
```
Node: `await ow.job("render pack", () => render(name), { detail: { pack: name } })`, and
`ow.note("midi")` for hardware.
In Python it also works as a decorator (`@job("nightly sync")`) and with `async with`. It records duration,
ok/failed, and who started it. A job handed to a worker thread loses track of who started it, so
capture that in the request handler with `who = current_actor()` and pass `trigger=who` to the job.

The app name comes from the nearest `.overwatch.toml` above the server's working directory, or pass
`app="..."`. Overwatch catches its own errors and prints them to stderr, so it can't take an app down.

## Updates

1. Change things here, run the tests, and cut a release (see [AGENTS.md](AGENTS.md#releasing)).
   Only tagged releases reach app repos. Uncommitted or untagged work never does.
2. See who is behind: `overwatch outdated`
3. Upgrade the apps you want:
   ```
   overwatch upgrade /path/to/repo           # to the latest release
   overwatch upgrade /path/to/repo --to v0.1.0
   overwatch upgrade --all
   ```
   Each upgrade is a normal diff in that app's repo: review it, commit it, restart the app.
   If someone edited the vendored copy inside an app, the upgrade refuses to overwrite it. Move the edit
   upstream to this repo, then rerun with `--force`.

The CLI and the hooks always run from this checkout, so changes to them reach every app as soon as you
pull here.

## How time is counted
- `report` ends with totals where each minute counts once, even when several apps were busy at the same
  time. Example: an agent servicing one app while you use another. The per-app columns add those
  minutes to each app.
- Heartbeats extend a *span*. A long enough gap starts a new one (using: 90 s; servicing: 15 min).
- Servicing time starts with one of your prompts. Tool activity keeps it going only within 30 min of your
  last prompt, so a long autonomous run started by one prompt doesn't count as hours of your time.
- Two sessions on the same app at once share one span, so time isn't double-counted.
- Commits are logged but don't start servicing time on their own, because daemons commit too.
- Claude Code vs. agent runs: Claude's own "attended session" flag. Antigravity: the desktop app and IDE
  count as you; the CLI counts as you when it has a terminal; `agy -p` and the remote daemon count as agents.
  Set `OVERWATCH_AGENT=1` on any automation to mark it as an agent, or list the variables your own
  schedulers already set under `agent_env` in config.toml (`overwatch init --agent-env NAME`).
- Antigravity has no "user prompt" event. The first model call after a turn ends counts as your next prompt.

## Not covered (yet)
- Hand-editing in an editor without an agent, and Codex sessions: only their commits show up.
- Antigravity token counts come from an undocumented storage format (see AGENTS.md). If a future
  Antigravity version changes it, token rows stop appearing but time tracking keeps working.
- A machine without the backup folder mounted keeps its data local until it is; nothing is lost.

## Development
```
python3 -m unittest discover tests
```
See [AGENTS.md](AGENTS.md) for layout, rules and releasing.

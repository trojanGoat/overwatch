"""Input from hardware that talks to the app's *server* (USB MIDI gear, controllers,
foot pedals, a hardware panel), counted as you using the app.

    from overwatch import activity
    activity.note("midi")          # call on each incoming note / control change
    activity.note("pads", 3)

Counts only: never which note or key. Calls are cheap: they're added up in
memory and written about every 30 seconds (and at exit), so calling this for
every MIDI message is fine. Each write also counts as 30 s of you using the app,
so playing the hardware with the web page open but untouched still shows as use.

Browser input (keyboard, mouse, scroll, touch, controllers, Web MIDI) is counted
by ow.js. This module is only for input the browser never sees.
"""
from __future__ import annotations

import atexit
import threading
import time

from . import config, store

FLUSH_EVERY = 30.0
_lock = threading.Lock()
# (database, app, source) -> counts. The database is fixed when the input is
# noted, so a later flush can't write it somewhere else.
_pending: dict[tuple[str, str, str], dict[str, int]] = {}
_last_flush = 0.0
_timer: threading.Timer | None = None


def note(kind: str = "other", n: int = 1, *, app: str | None = None, source: str = "device") -> None:
    """Count `n` inputs of `kind` (keys, clicks, pads, midi, other). Never raises."""
    global _timer
    try:
        app = app or config.app_name()
        with _lock:
            bucket = _pending.setdefault((str(store.db_path()), app, source), {})
            bucket[kind] = bucket.get(kind, 0) + int(n)
            # abs(): if the clock jumped backwards (time sync), flush rather than stall
            due = abs(time.time() - _last_flush) >= FLUSH_EVERY
            if not due and _timer is None:
                _timer = threading.Timer(FLUSH_EVERY, flush)
                _timer.daemon = True
                _timer.start()
        if due:
            flush()
    except Exception:  # noqa: BLE001
        pass


def flush() -> None:
    global _last_flush, _timer
    with _lock:
        batch = dict(_pending)
        _pending.clear()
        _last_flush = time.time()
        if _timer is not None:
            _timer.cancel()
            _timer = None
    if not batch:
        return
    from pathlib import Path
    for (db, app, source), counts in batch.items():
        try:
            with store.Tx(Path(db)) as con:
                span = store.beat(con, app, "use", human=True)
                store.add_activity(con, app, "use", source, counts, span)
        except Exception:  # noqa: BLE001
            pass
    try:
        store.maybe_backup()
    except Exception:  # noqa: BLE001
        pass


atexit.register(flush)

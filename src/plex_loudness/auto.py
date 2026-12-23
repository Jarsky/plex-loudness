"""Automatic queueing and importing, run by the controller. Off unless switched on.

    <work_dir>/auto.json   {"queue": true, "import": false, "interval_hours": 6, "libraries": [],
                            "since": "7d", "last_scan": 1766540000, "last_backup": 0}

* **queue**: every interval_hours, queue the tracks of files added or replaced since the last scan that
  have no loudness data and aren't queued yet, as a batch named "auto". The first scan looks back
  `since` (default 7 days). Old files without data are left to the batches you queue yourself.
  Each scan also marks tracks whose file has left Plex (deleted or replaced) in waiting batches as
  skipped, so workers don't open files that aren't there any more.
* **import**: import finished *auto* batches into Plex. The usual import safety applies (never
  overwrites data Plex has, skips files that changed since measuring), and the Plex database is
  backed up before the first import of each day. Batches you queue yourself are never imported
  automatically.

Both are off by default. With no auto.json at all, nothing happens.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .analysis import FULL
from .batches import Queue, _shared, _write_json
from .catalog import Filter, parse_when, select_jobs, stream_extra, summarize
from .importer import apply_import, plan_import
from .plexdb import PlexDB

FILE = "auto.json"
OVERLAP = 3600            # each scan looks back an extra hour, for files Plex was still scanning
BACKUP_EVERY = 86400      # auto-import backs the database up at most this often


@dataclass
class AutoSettings:
    queue: bool = False
    import_: bool = False
    interval_hours: float = 6
    libraries: list[int] = field(default_factory=list)   # library ids; empty = all video libraries
    since: str = "7d"                                     # how far the first scan looks back
    last_scan: float = 0
    last_backup: float = 0
    last_result: str = ""

    @property
    def enabled(self) -> bool:
        return self.queue or self.import_

    def due(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return now - self.last_scan >= self.interval_hours * 3600

    def describe(self) -> str:
        if not self.enabled:
            return "off"
        bits = []
        if self.queue:
            libs = f"libraries {','.join(map(str, self.libraries))}" if self.libraries else "all libraries"
            bits.append(f"queue new/replaced files every {self.interval_hours:g}h ({libs})")
        bits.append("import auto batches" if self.import_ else "import by hand")
        return "; ".join(bits)

    def status(self, now: float | None = None) -> str:
        text = self.describe()
        if self.queue and self.last_scan:
            nxt = self.last_scan + self.interval_hours * 3600
            text += (f" | last scan {dt.datetime.fromtimestamp(self.last_scan):%a %H:%M}"
                     f", next {dt.datetime.fromtimestamp(max(nxt, now or time.time())):%a %H:%M}")
        if self.last_result:
            text += f" | {self.last_result}"
        return text


def load_auto(work_dir: str | Path) -> AutoSettings:
    path = Path(work_dir) / FILE
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return AutoSettings()
    data["import_"] = data.pop("import", False)
    known = {k: v for k, v in data.items() if k in AutoSettings.__dataclass_fields__}
    return AutoSettings(**known)


def save_auto(work_dir: str | Path, settings: AutoSettings) -> None:
    path = Path(work_dir) / FILE
    data = asdict(settings)
    data["import"] = data.pop("import_")
    _write_json(path, data)
    _shared(path, 0o666)


def prune_gone(db: PlexDB, queue: Queue) -> int:
    """Mark waiting tracks whose file has left Plex as skipped. Returns how many."""
    total = 0
    for batch in queue.batches():
        if batch.imported or batch.cancelled:
            continue
        waiting = [stream["stream_id"] for _job, stream in batch.pending()]
        if not waiting:
            continue
        busy = batch.live_claims()
        waiting = [sid for sid in waiting if sid not in busy]
        present = set()
        for start in range(0, len(waiting), 500):
            present.update(stream_extra(db, waiting[start:start + 500]))
        total += batch.mark_gone([sid for sid in waiting if sid not in present])
    return total


def scan(db: PlexDB, queue: Queue, settings: AutoSettings, now: float | None = None,
         created_by: str = "auto") -> dict:
    """One automatic scan: drop vanished tracks, then queue new and replaced files. Updates settings."""
    now = time.time() if now is None else now
    since = (settings.last_scan - OVERLAP) if settings.last_scan else parse_when(settings.since)
    gone = prune_gone(db, queue)
    flt = Filter(sections=list(settings.libraries), added_since=int(since))
    jobs = select_jobs(db, flt, skip=queue.queued_streams())
    size = summarize(jobs)
    batch = None
    if jobs:
        batch = queue.create("auto", jobs, FULL.as_dict(), flt.describe(), created_by=created_by, auto=True)
    settings.last_scan = now
    settings.last_result = (f"queued {size['files']} files / {size['tracks']} tracks" if batch
                            else "nothing new") + (f", {gone} gone tracks skipped" if gone else "")
    return {"batch": batch.id if batch else None, "gone": gone, **size}


def import_finished(db: PlexDB, queue: Queue, settings: AutoSettings, now: float | None = None,
                    log=print) -> list[dict]:
    """Import every finished, not yet imported auto batch. Updates settings.last_backup."""
    now = time.time() if now is None else now
    done = []
    for batch in queue.batches():
        if not batch.auto or batch.imported or batch.summary()["state"] != "finished":
            continue
        plan = plan_import(db, list(batch.results().values()))
        backup = bool(plan.statements) and now - settings.last_backup >= BACKUP_EVERY
        result = apply_import(db, plan, backup=backup, progress=lambda _text: None) if plan.statements else \
            {"written": 0, "verified": 0, "backup": None}
        if result["backup"]:
            settings.last_backup = now
        batch.mark_imported({"written": result["written"], "backup": result["backup"], "auto": True})
        log(f"auto-import {batch.id}: {plan.describe()}; verified {result['verified']}/{result['written']}")
        done.append({"batch": batch.id, **result})
    return done


def run_once(db: PlexDB, queue: Queue, work_dir: str | Path, force_scan: bool = False, log=print) -> AutoSettings:
    """What the daemon does each minute: scan when due, import finished auto batches."""
    settings = load_auto(work_dir)
    changed = False
    if settings.queue and (force_scan or settings.due()):
        result = scan(db, queue, settings, created_by=os.uname().nodename)
        log(f"auto-scan: {settings.last_result}" + (f" -> batch {result['batch']}" if result["batch"] else ""))
        changed = True
    if settings.import_ and import_finished(db, queue, settings, log=log):
        changed = True
    if changed:
        fresh = load_auto(work_dir)       # keep on/off changes made while we worked
        fresh.last_scan, fresh.last_backup, fresh.last_result = \
            settings.last_scan, settings.last_backup, settings.last_result
        save_auto(work_dir, fresh)
    return settings


def daemon(config, tick: float = 60) -> int:
    """The controller container's main process. Idle while auto is off; never exits on errors."""
    stop = {"now": False}

    def handle(_sig, _frame):
        stop["now"] = True

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    db, queue = PlexDB(config.plex), Queue(config.work_dir)
    print(f"plex-loudness auto: {load_auto(config.work_dir).describe()}"
          " (change with `plex-loudness auto on|off`)", flush=True)
    last_state = None
    while not stop["now"]:
        settings = load_auto(config.work_dir)
        if settings.describe() != last_state:
            if last_state is not None:
                print(f"{time.strftime('%H:%M:%S')} auto: {settings.describe()}", flush=True)
            last_state = settings.describe()
        wait = tick
        if settings.enabled:
            try:
                run_once(db, queue, config.work_dir,
                         log=lambda text: print(f"{time.strftime('%H:%M:%S')} {text}", flush=True))
            except (Exception, SystemExit) as exc:       # PlexDBError is a SystemExit; keep running
                print(f"{time.strftime('%H:%M:%S')} auto: error: {exc} (trying again in 15 min)",
                      file=sys.stderr, flush=True)
                wait = 900
        for _ in range(int(wait)):
            if stop["now"]:
                break
            time.sleep(1)
    return 0

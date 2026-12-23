"""plex-loudness: the controller. Runs where Plex runs; queues work, shows progress, imports results.

Start the TUI with `plex-loudness tui` (or no arguments in a terminal), or use the commands below.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

from . import __version__
from .analysis import Mode
from .auto import daemon as auto_daemon
from .auto import load_auto, run_once, save_auto
from .batches import Queue, run_seconds
from .catalog import Filter, libraries, parse_when, parse_years, resolve_sections, select_jobs, stream_extra, summarize
from .compare import compare, format_report, plex_reference
from .config import load
from .importer import apply_import, plan_import, selftest
from .plexdb import PlexDB
from .resources import describe as describe_resources
from .resources import overloaded
from .schedule import load_schedule, parse_days, parse_time, save_schedule


def human(seconds: float) -> str:
    seconds = int(seconds or 0)
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    if seconds < 86400 * 2:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    return f"{seconds / 86400:.1f}d"


def filter_from_args(db: PlexDB, args) -> Filter:
    try:
        year_from, year_to = parse_years(args.year or "")
        return Filter(sections=resolve_sections(db, args.library or []), added_since=parse_when(args.added_since),
                      added_before=parse_when(args.added_before), year_from=year_from, year_to=year_to,
                      items=args.items or [], include_done=getattr(args, "force", False), limit=args.limit,
                      newest_first=not getattr(args, "oldest_first", False), text=getattr(args, "title", None) or "")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def load_records(queue: Queue, ref: str) -> tuple[dict[int, dict], str]:
    """Results from a batch id or a .jsonl results file."""
    path = Path(ref)
    if path.suffix == ".jsonl" and path.is_file():
        records = {}
        with open(path) as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                records[record["stream_id"]] = record
        return records, path.name
    batch = queue.get(ref)
    return batch.results(), f"{batch.id} ({batch.data.get('mode', {}).get('name', 'full')})"


# --------------------------------------------------------------------------- commands

def cmd_libraries(config, args) -> int:
    rows = libraries(PlexDB(config.plex))
    print(f"{'id':>4}  {'library':<28}{'type':<8}{'done':>8}{'items':>8}{'pct':>7}")
    for row in rows:
        pct = 100 * row["done"] / row["items"] if row["items"] else 0
        kind = "movies" if row["type"] == 1 else "shows"
        print(f"{row['id']:>4}  {row['name'][:27]:<28}{kind:<8}{row['done']:>8}{row['items']:>8}{pct:>6.1f}%")
    return 0


def print_batches(queue: Queue, limit: int = 15) -> None:
    batches = queue.batches()[-limit:]
    if not batches:
        print("No batches yet. Create one with: plex-loudness queue --library 'TV Shows'")
        return
    print(f"{'batch':<34}{'mode':<8}{'state':<10}{'tracks':>7}{'ok':>7}{'failed':>7}{'running':>8}{'audio h':>9}  filter")
    for batch in batches:
        s = batch.summary()
        print(f"{s['id'][:33]:<34}{s['mode'][:7]:<8}{s['state']:<10}{s['tracks']:>7}{s['ok']:>7}{s['failed']:>7}"
              f"{s['running']:>8}{s['hours_done']:>5.0f}/{s['hours']:<4.0f}  {s['filter'][:50]}"
              + (f"  ({s['gone']} gone)" if s.get("gone") else ""))


def print_workers(queue: Queue) -> None:
    workers = queue.workers()
    print(f"schedule: {load_schedule(queue.work).status()}")
    print(f"auto: {load_auto(queue.work).status()}")
    if not workers:
        print("No workers have reported in yet.")
        return
    for w in workers:
        state = "alive" if w["alive"] else f"silent for {human(time.time() - w['updated'])}"
        if w.get("paused") or w.get("pause_requested"):
            state += ", PAUSED" if w.get("paused") else ", pause requested"
        if w["alive"] and w.get("off_hours"):
            state += ", outside the schedule"
        print(f"worker {w['name']}: {state}, {len(w.get('active', []))}/{w.get('slots', '?')} busy, "
              f"{w.get('ok', 0)} ok / {w.get('failed', 0)} failed, {w.get('audio_hours', 0):.1f} h of audio, "
              f"{w.get('rate', 0):.0f}x real time, v{w.get('version', '?')}")
        res = w.get("resources") or {}
        if res and w["alive"]:
            cpu, mem, host = describe_resources(res)
            warn = "  (host overloaded: fewer WORKERS would be as fast)" if overloaded(res) else ""
            print(f"    using {cpu}, {mem}  |  host {host}{warn}")


def cmd_status(config, args) -> int:
    queue = Queue(config.work_dir)
    if not args.no_plex:
        cmd_libraries(config, args)
        print()
    print_batches(queue)
    print()
    print_workers(queue)
    return 0


def cmd_queue(config, args) -> int:
    db = PlexDB(config.plex)
    flt = filter_from_args(db, args)
    try:
        mode = Mode.parse(args.mode, args.samples, args.sample_seconds)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    queue = Queue(config.work_dir)
    queued = queue.queued_streams()
    everything = select_jobs(db, flt)
    jobs = select_jobs(db, flt, skip=queued)
    size = summarize(jobs)
    skipped = sum(len(j["streams"]) for j in everything) - size["tracks"] if queued else 0
    print(f"Selected: {size['files']} files, {size['tracks']} audio tracks, {size['hours']:,.0f} h of audio"
          f" ({flt.describe()}; mode {mode.name})")
    if not args.force:
        print("  Tracks that already have loudness data are skipped (--force re-measures them and overwrites on import).")
    if skipped > 0:
        print(f"  {skipped} tracks are already queued in a batch that isn't imported yet, so they're left out.")
    if args.dry_run or not size["tracks"]:
        return 0
    names = {row["id"]: row["name"] for row in libraries(db)}
    name = args.name or (", ".join(names[s] for s in flt.sections) if flt.sections else "all libraries")
    batch = queue.create(name, jobs, mode.as_dict(), flt.describe(), created_by=os.uname().nodename,
                         overwrite=args.force)
    print(f"Queued batch {batch.id}{' (forced: import will overwrite existing data)' if args.force else ''}."
          f" Workers pick it up within {config.worker.poll_seconds:g}s.")
    return 0


def cmd_check(config, args) -> int:
    """Which audio tracks of the matching items have loudness data. One quick database query, no media read."""
    db = PlexDB(config.plex)
    flt = filter_from_args(db, args)
    flt.include_done, flt.limit, flt.text = True, 0, args.title or ""
    if not (flt.text or flt.items or flt.sections or flt.year_from or flt.year_to or flt.added_since):
        raise SystemExit("Say what to check: a title, --items, --library, --year or --added-since")
    jobs = select_jobs(db, flt)
    if not jobs:
        print("No matching files")
        return 1
    extra = {}
    ids = [st["stream_id"] for j in jobs for st in j["streams"]]
    for start in range(0, len(ids), 500):
        extra.update(stream_extra(db, ids[start:start + 500]))
    queued = Queue(config.work_dir).queued_streams()
    shown = jobs[: args.limit or len(jobs)]
    for job in shown:
        print(f"{job['title']}  [item {job['item_id']}]  {job['file']}")
        for st in job["streams"]:
            data = json.loads(extra.get(st["stream_id"], {}).get("extra_data") or "{}")
            if "ln:loudness" in data:
                state = f"loudness {data['ln:loudness']} LUFS, peak {data.get('ln:peak')} dBTP"
            else:
                state = "no loudness data" + (" (queued)" if st["stream_id"] in queued else "")
            print(f"    track {st['index']:<3} {st['codec'] or '?':<7} {st['channels'] or '?'}ch"
                  f" {st['language'] or '':<4} {state}")
    if len(shown) < len(jobs):
        print(f"... and {len(jobs) - len(shown)} more files (--limit 0 shows all)")
    have = sum(1 for sid in ids if "ln:loudness" in (extra.get(sid, {}).get("extra_data") or ""))
    print(f"{have}/{len(ids)} audio tracks in {len(jobs)} files have loudness data."
          " To redo some: plex-loudness queue --items <item> --force")
    return 0


def cmd_auto(config, args) -> int:
    """Show or change automatic queueing/importing (stored in the shared folder; off by default)."""
    settings = load_auto(config.work_dir)
    if args.action == "daemon":
        return auto_daemon(config)
    if args.action == "run":
        if not settings.enabled:
            print("auto is off: nothing to do (switch it on with `plex-loudness auto on`)")
            return 0
        settings = run_once(PlexDB(config.plex), Queue(config.work_dir), config.work_dir, force_scan=True)
        print(f"auto: {settings.status()}")
        return 0
    if args.action == "off":
        settings.queue = settings.import_ = False
    elif args.action == "on" or args.interval or args.library or args.since or args.imports is not None:
        try:
            if args.interval:
                settings.interval_hours = parse_hours(args.interval)
            if args.since:
                parse_when(args.since)
                settings.since = args.since
                settings.last_scan = 0                  # the next scan looks back this far
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        if args.library:
            settings.libraries = resolve_sections(PlexDB(config.plex), args.library)
        if args.imports is not None:
            settings.import_ = args.imports
        if args.action == "on":
            settings.queue = True
    else:
        print(f"auto: {settings.status()}")
        return 0
    save_auto(config.work_dir, settings)
    print(f"auto: {settings.status()}")
    if settings.queue and not settings.last_scan:
        print(f"The first scan runs within a minute and looks back {settings.since}.")
    return 0


def parse_hours(text: str) -> float:
    """'6h', '30m', '1d' or a number of hours."""
    text = text.strip().lower()
    factor = {"m": 1 / 60, "h": 1, "d": 24}.get(text[-1:])
    try:
        hours = float(text[:-1]) * factor if factor else float(text)
    except ValueError:
        raise ValueError(f"Use an interval like 6h, 30m or 1d, not {text!r}") from None
    if hours < 0.25:
        raise ValueError("The interval must be at least 15 minutes")
    return hours


def cmd_batches(config, args) -> int:
    queue = Queue(config.work_dir)
    if args.action == "list":
        print_batches(queue, args.limit)
        return 0
    if not args.batch:
        raise SystemExit(f"batches {args.action} needs a batch id")
    batch = queue.get(args.batch)
    if args.action == "show":
        s = batch.summary()
        print(json.dumps({k: v for k, v in s.items()}, indent=2, default=str))
        failed = [r for r in batch.results().values() if r["status"] == "failed"]
        for record in failed[:20]:
            print(f"FAILED {record.get('file', '')}: {record.get('error', '')[:200]}")
    elif args.action == "cancel":
        batch.cancel()
        print(f"Cancelled {batch.id}: workers finish the tracks they're on and take no more.")
    elif args.action == "pause":
        batch.pause()
        print(f"Paused {batch.id}: running tracks are frozen (no CPU) within a few seconds and no new ones start."
              f" Resume with: plex-loudness batches resume {batch.id}")
    elif args.action == "resume":
        batch.resume()
        print(f"Resumed {batch.id}: frozen tracks carry on where they stopped")
        for name in queue.paused_workers():
            print(f"Note: worker {name} is paused itself, so its tracks stay frozen."
                  f" Resume it with: plex-loudness workers resume {name}")
    elif args.action == "retry":
        print(f"{batch.id}: {batch.retry_failed()} failed tracks will be tried again")
    elif args.action == "delete":
        if not args.yes:
            raise SystemExit("Deleting removes its results too. Add --yes to confirm.")
        queue.delete(batch)
        print(f"Deleted {batch.id}")
    return 0


def cmd_workers(config, args) -> int:
    """List workers, or pause/resume one (or all): pausing frees the CPU without losing progress."""
    queue = Queue(config.work_dir)
    if args.action == "list":
        print_workers(queue)
        return 0
    if not args.worker:
        raise SystemExit(f"workers {args.action} needs a worker name, or 'all'")
    names = [w["name"] for w in queue.workers()] if args.worker == "all" else [queue.get_worker(args.worker)["name"]]
    for name in names:
        if args.action == "pause":
            queue.pause_worker(name)
            print(f"Pausing {name}: its running tracks freeze within a few seconds and it takes no new ones.")
        else:
            queue.resume_worker(name)
            print(f"Resuming {name}")
    return 0


def cmd_schedule(config, args) -> int:
    """Show or change when workers may run. Outside the window they pause themselves."""
    schedule = load_schedule(config.work_dir)
    if args.action == "show" and not (args.days or args.start or args.end):
        print(f"schedule: {schedule.status()}")
        return 0
    if args.action == "off":
        schedule.enabled = False
    else:                                  # on / set (or show with options)
        try:
            if args.days:
                schedule.days = parse_days(args.days)
            if args.start:
                schedule.start = parse_time(args.start)
            if args.end:
                schedule.end = parse_time(args.end)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        schedule.enabled = True
    save_schedule(config.work_dir, schedule)
    print(f"schedule: {schedule.status()}")
    if schedule.enabled:
        print("Outside the window workers freeze their running tracks (progress kept) and start no new ones."
              " Times are each worker's local time.")
    return 0


def cmd_watch(config, args) -> int:
    queue = Queue(config.work_dir)
    while True:
        lines = [f"plex-loudness {__version__} | {dt.datetime.now():%H:%M:%S} | work dir {config.work_dir}", ""]
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            print_batches(queue, 8)
            print()
            print_workers(queue)
        lines.append(buffer.getvalue())
        for w in queue.workers():
            if not w["alive"]:
                continue
            for a in w.get("active", []):
                pct = f"{100 * a['position'] / a['total']:.0f}%" if a.get("total") else "?"
                lines.append(f"  {w['name'][:10]:<11}{human(run_seconds(a)):>8} {pct:>5} "
                             f"{a.get('rss_mb', 0):>5}MB  {a['title'][:60]} [{a['codec']}]")
        if args.once:
            print("\n".join(lines))
            return 0
        sys.stdout.write("\033[H\033[2J" + "\n".join(lines) + "\n(Ctrl+C to quit)\n")
        sys.stdout.flush()
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0


def cmd_import(config, args) -> int:
    db, queue = PlexDB(config.plex), Queue(config.work_dir)
    records, label = load_records(queue, args.source)
    forced = False
    if not args.source.endswith(".jsonl"):
        forced = queue.get(args.source).overwrite
    plan = plan_import(db, list(records.values()), args.allow_sampled, args.overwrite or forced)
    if forced and not args.overwrite:
        print("This batch was queued with --force: existing loudness data is overwritten.")
    print(f"{label}: {plan.describe()}")
    if args.dry_run or not plan.statements:
        if plan.statements:
            print("Dry run. First change:\n  " + plan.statements[0][:300])
        return 0
    question = f"Back up the database and write {plan.write} audio tracks into Plex? [y/N] "
    if not args.yes and sys.stdin.isatty() and input(question).lower() != "y":
        print("Cancelled")
        return 1
    result = apply_import(db, plan, backup=not args.no_backup)
    print(f"Verified: {result['verified']}/{result['written']} tracks now carry loudness data")
    if not args.source.endswith(".jsonl"):
        queue.get(args.source).mark_imported({"written": result["written"], "backup": result["backup"]})
    return 0 if result["verified"] == result["written"] else 1


def cmd_compare(config, args) -> int:
    queue = Queue(config.work_dir)
    test, label = load_records(queue, args.results)
    if args.plex or not args.reference:
        reference, ref_label = plex_reference(PlexDB(config.plex), list(test)), "Plex"
    else:
        reference, ref_label = load_records(queue, args.reference)
    result = compare(test, reference)
    if not result["tracks"]:
        raise SystemExit("No audio tracks in common to compare")
    print(format_report(result, label, ref_label))
    return 0


def cmd_selftest(config, args) -> int:
    ok, total, problems = selftest(PlexDB(config.plex), args.rows)
    for problem in problems:
        print("MISMATCH", problem)
    print(f"selftest: {ok}/{total} existing rows rebuilt byte for byte")
    return 0 if ok == total else 1


def cmd_backup(config, args) -> int:
    print(PlexDB(config.plex).backup())
    return 0


def cmd_config(config, args) -> int:
    print(f"# loaded from: {config.source or '(defaults, no config file found)'}")
    print(json.dumps({"work_dir": config.work_dir, "plex": vars(config.plex), "worker": vars(config.worker)}, indent=2))
    return 0


def cmd_tui(config, args) -> int:
    try:
        from .tui import run
    except ImportError as exc:
        raise SystemExit(f"The TUI needs Textual ({exc}). Install with: pip install 'plex-loudness[tui]'"
                         " or use the Docker image.") from None
    return run(config)


# --------------------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="plex-loudness", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", help="config file (default: search, see README)")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("tui", help="interactive controller (default in a terminal)")
    sub.add_parser("libraries", help="video libraries and how much is analysed")
    p = sub.add_parser("status", help="libraries, batches and workers")
    p.add_argument("--no-plex", action="store_true", help="skip the database (batches and workers only)")

    p = sub.add_parser("queue", help="queue audio tracks for the workers")
    p.add_argument("--library", action="append", metavar="NAME|ID", help="library to include (repeatable)")
    p.add_argument("--added-since", metavar="WHEN",
                   help="file added or replaced since: 30d, 6w, 3m, 1y or YYYY-MM-DD (an upgraded file counts as new)")
    p.add_argument("--added-before", metavar="WHEN", help="file added or replaced before (same formats)")
    p.add_argument("--year", metavar="RANGE", help="release year: 2001, 1990-1999, 2010-, -1980")
    p.add_argument("--items", type=int, nargs="+", metavar="ID", help="only these Plex item ids")
    p.add_argument("--title", metavar="TEXT", help="only titles, show names or file paths containing this")
    p.add_argument("--limit", type=int, default=0, help="at most this many files")
    p.add_argument("--oldest-first", action="store_true", help="default order is newest additions first")
    p.add_argument("--force", action="store_true",
                   help="re-measure tracks that already have loudness data; importing the batch overwrites it")
    p.add_argument("--include-done", dest="force", action="store_true", help=argparse.SUPPRESS)  # pre-2.4 name
    p.add_argument("--mode", default="full", choices=["full", "quick", "sampled"],
                   help="full = exact (default); quick = 24x30 s samples, approximate; sampled = custom")
    p.add_argument("--samples", type=int, default=0)
    p.add_argument("--sample-seconds", type=float, default=30)
    p.add_argument("--name", help="batch name (default: library names)")
    p.add_argument("--dry-run", action="store_true", help="only show how much would be queued")

    p = sub.add_parser("check", help="which audio tracks have loudness data (quick, reads only the database)")
    p.add_argument("title", nargs="?", help="part of a title or file path")
    p.add_argument("--library", action="append", metavar="NAME|ID")
    p.add_argument("--items", type=int, nargs="+", metavar="ID", help="Plex item ids")
    p.add_argument("--year", metavar="RANGE")
    p.add_argument("--added-since", metavar="WHEN")
    p.add_argument("--added-before", metavar="WHEN")
    p.add_argument("--limit", type=int, default=20, help="show at most this many files (0 = all)")

    p = sub.add_parser("auto", help="automatic queueing of new/replaced files and importing (off by default)",
                       description="auto on: every --interval, queue files added or replaced since the last scan "
                                   "that have no loudness data and aren't queued yet (batch 'auto'). "
                                   "--import also imports finished auto batches into Plex (backing the database "
                                   "up once a day). auto off stops both. Settings live in the shared folder; "
                                   "the controller container runs them.")
    p.add_argument("action", nargs="?", default="show", choices=["show", "on", "off", "set", "run", "daemon"],
                   help="run = scan and import now; daemon = the controller's background loop")
    p.add_argument("--interval", metavar="6h", help="how often to scan (default 6h)")
    p.add_argument("--library", action="append", metavar="NAME|ID", help="only these libraries (default: all)")
    p.add_argument("--since", metavar="WHEN", help="how far the first scan looks back (default 7d)")
    imp = p.add_mutually_exclusive_group()
    imp.add_argument("--import", dest="imports", action="store_true", default=None,
                     help="also import finished auto batches into Plex")
    imp.add_argument("--no-import", dest="imports", action="store_false", help="import auto batches by hand")

    p = sub.add_parser("batches", help="list or manage batches")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "show", "pause", "resume", "cancel", "retry", "delete"],
                   help="pause freezes running tracks and keeps their progress; resume carries on;"
                        " cancel lets running tracks finish and starts no more")
    p.add_argument("batch", nargs="?", help="batch id (a unique prefix is enough)")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--yes", action="store_true")

    p = sub.add_parser("workers", help="list workers, or pause/resume one to free its CPU")
    p.add_argument("action", nargs="?", default="list", choices=["list", "pause", "resume"])
    p.add_argument("worker", nargs="?", help="worker name (a unique prefix is enough), or 'all'")

    p = sub.add_parser("schedule", help="when workers may run, e.g. --days mon-thu --from 02:00 --to 10:00",
                       description="Workers only measure inside the window; outside it they pause (running "
                                   "tracks frozen, progress kept). 'off' runs 24x7. A window like 22:00-06:00 "
                                   "crosses midnight and belongs to the day it starts on.")
    p.add_argument("action", nargs="?", default="show", choices=["show", "set", "on", "off"])
    p.add_argument("--days", help="mon-thu, mon,wed,fri, weekdays, weekends or all")
    p.add_argument("--from", dest="start", metavar="HH:MM", help="window start")
    p.add_argument("--to", dest="end", metavar="HH:MM", help="window end (same as start = all day)")

    p = sub.add_parser("watch", help="live text view of batches and workers")
    p.add_argument("--interval", type=float, default=5)
    p.add_argument("--once", action="store_true")

    p = sub.add_parser("import", help="write a batch's results into Plex (backs up first)")
    p.add_argument("source", help="batch id, or a results .jsonl file")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    p.add_argument("--overwrite", action="store_true", help="replace loudness data Plex already has")
    p.add_argument("--allow-sampled", action="store_true", help="also import approximate (quick/sampled) results")
    p.add_argument("--no-backup", action="store_true")

    p = sub.add_parser("compare", help="compare results with another batch, or with Plex's values")
    p.add_argument("results", help="batch id or results .jsonl")
    p.add_argument("reference", nargs="?", help="batch id or .jsonl to compare against (default: Plex)")
    p.add_argument("--plex", action="store_true", help="compare against Plex's stored values")

    p = sub.add_parser("selftest", help="check we can rebuild Plex's extra_data exactly")
    p.add_argument("--rows", type=int, default=20000)
    sub.add_parser("backup", help="online backup of the Plex database")
    sub.add_parser("config", help="show the effective configuration")
    sub.add_parser("worker", help="run a worker here (same as plex-loudness-worker)", add_help=False)
    return parser


COMMANDS = {"tui": cmd_tui, "libraries": cmd_libraries, "status": cmd_status, "queue": cmd_queue,
            "batches": cmd_batches, "check": cmd_check, "auto": cmd_auto, "workers": cmd_workers, "schedule": cmd_schedule, "watch": cmd_watch, "import": cmd_import, "compare": cmd_compare,
            "selftest": cmd_selftest, "backup": cmd_backup, "config": cmd_config}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    positional = [a for i, a in enumerate(argv) if not a.startswith("-") and (i == 0 or argv[i - 1] != "--config")]
    if positional[:1] == ["worker"]:
        from .worker import main as worker_main
        rest = list(argv)
        rest.remove("worker")
        return worker_main(rest)
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load(args.config)
    command = args.command or ("tui" if sys.stdin.isatty() and sys.stdout.isatty() else None)
    if not command:
        parser.print_help()
        return 1
    return COMMANDS[command](config, args)


if __name__ == "__main__":
    sys.exit(main())

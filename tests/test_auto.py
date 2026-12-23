"""2.4: skipping already-queued tracks, --force, and the automatic scan/import (off by default)."""

import json
import time

import pytest
from test_core import FakeDB

from plex_loudness.auto import AutoSettings, import_finished, load_auto, prune_gone, run_once, save_auto, scan
from plex_loudness.batches import Queue
from plex_loudness.catalog import Filter, select_jobs, summarize
from plex_loudness.cli import parse_hours
from plex_loudness.importer import plan_import

LN = {"ln:loudness": "-20.00", "ln:peak": "-1.00", "ln:lra": "5.00", "ln:threshold": "-30.00",
      "ln:gainOffset": "4.00", "ln:loudnessAnalysisVersion": "0.02"}
HAS_DATA = json.dumps({"ln:loudness": "-25.00", "url": "ln%3Aloudness=-25%2E00"}, separators=(",", ":"))


class WritableDB(FakeDB):
    """FakeDB that also takes the import's writes (Plex SQLite dot-commands dropped)."""
    def run(self, sql, readonly=True, timeout=600):
        self.con.executescript("\n".join(line for line in sql.splitlines() if not line.startswith(".")))
        return ""

    def backup(self):
        self.backups = getattr(self, "backups", 0) + 1
        return "/backup"


def finish(batch, status="ok"):
    for job, stream in batch.tracks():
        batch.add_result("w", {"stream_id": stream["stream_id"], "status": status, "at": time.time(), "retry": 0,
                               "mode": "full", "size": job["size"], "ln": LN})


def test_queueing_skips_tracks_already_queued(tmp_path):
    now = int(time.time())
    db, queue = FakeDB(), Queue(tmp_path)
    for n in (1, 2, 3):
        db.add_movie(n, added_at=now, stream_created_at=now)
    first = queue.create("a", select_jobs(db, Filter(limit=2)), {"name": "full"}, "", "t")
    assert queue.queued_streams() == {1, 2}
    again = select_jobs(db, Filter(), skip=queue.queued_streams())
    assert [j["item_id"] for j in again] == [3]
    assert summarize(again)["tracks"] == 1
    # the limit counts files left after skipping
    assert [j["item_id"] for j in select_jobs(db, Filter(limit=1), skip={1, 2})] == [3]
    # measured but not imported: still counts as queued; failed or imported: free to queue again
    finish(first)
    assert queue.queued_streams() == {1, 2}
    first.mark_imported({"written": 2})
    assert queue.queued_streams() == set()


def test_failed_tracks_can_be_queued_again(tmp_path):
    db, queue = FakeDB(), Queue(tmp_path)
    db.add_movie(1, added_at=1, stream_created_at=1)
    batch = queue.create("a", select_jobs(db, Filter()), {"name": "full"}, "", "t")
    finish(batch, status="failed")
    assert queue.queued_streams() == set()


def test_manual_queue_skips_analysed_tracks_unless_forced(tmp_path):
    db = WritableDB()
    db.add_movie(1, added_at=1, stream_created_at=1)
    db.add_movie(2, added_at=1, stream_created_at=1, extra=HAS_DATA)
    assert [j["item_id"] for j in select_jobs(db, Filter())] == [1]
    forced = Filter(include_done=True)
    assert sorted(j["item_id"] for j in select_jobs(db, forced)) == [1, 2]
    assert "forced" in forced.describe()
    queue = Queue(tmp_path)
    batch = queue.create("redo", select_jobs(db, Filter(items=[2], include_done=True)), {"name": "full"}, "", "t",
                         overwrite=True)
    assert batch.overwrite and batch.summary()["overwrite"]
    finish(batch)
    # without the batch's force the existing value is kept; with it, it's replaced
    assert plan_import(db, list(batch.results().values())).has_data == 1
    plan = plan_import(db, list(batch.results().values()), overwrite=batch.overwrite)
    assert plan.write == 1


def test_auto_is_off_by_default_and_does_nothing(tmp_path):
    db, queue = FakeDB(), Queue(tmp_path)
    db.add_movie(1, added_at=int(time.time()), stream_created_at=int(time.time()))
    settings = load_auto(tmp_path)
    assert not settings.enabled and settings.describe() == "off"
    run_once(db, queue, tmp_path)
    assert queue.batches() == [] and not (tmp_path / "auto.json").exists()


def test_auto_scan_queues_new_and_replaced_files_once(tmp_path):
    now = int(time.time())
    db, queue = FakeDB(), Queue(tmp_path)
    db.add_movie(1, added_at=now - 86400, stream_created_at=now - 86400)        # new yesterday
    db.add_movie(2, added_at=now - 900 * 86400, stream_created_at=now - 3600)   # old movie, file replaced
    db.add_movie(3, added_at=now - 900 * 86400, stream_created_at=now - 900 * 86400)  # backlog: left alone
    db.add_movie(4, added_at=now - 86400, stream_created_at=now - 86400, extra=HAS_DATA)  # already analysed
    settings = AutoSettings(queue=True)
    result = scan(db, queue, settings, now=now)
    batch = queue.get(result["batch"])
    assert batch.auto and sorted(j["item_id"] for j in batch.data["jobs"]) == [1, 2]
    assert settings.last_scan == now and "queued 2 files" in settings.last_result
    # next scan: nothing new, and the queued tracks aren't queued twice even inside the overlap
    assert scan(db, queue, settings, now=now + 6 * 3600)["batch"] is None
    db.add_movie(5, added_at=now + 7 * 3600, stream_created_at=now + 7 * 3600)
    later = scan(db, queue, settings, now=now + 12 * 3600)
    assert [j["item_id"] for j in queue.get(later["batch"]).data["jobs"]] == [5]


def test_scan_skips_tracks_whose_file_left_plex(tmp_path):
    db, queue = FakeDB(), Queue(tmp_path)
    for n in (1, 2):
        db.add_movie(n, added_at=1, stream_created_at=1)
    batch = queue.create("a", select_jobs(db, Filter()), {"name": "full"}, "", "t")
    db.con.execute("DELETE FROM media_streams WHERE id = 2")       # replaced by Sonarr: new rows, old ones gone
    assert prune_gone(db, queue) == 1
    assert [s["stream_id"] for _j, s in batch.pending()] == [1]
    finish_one = {"stream_id": 1, "status": "ok", "at": time.time(), "retry": 0, "mode": "full", "size": 1, "ln": LN}
    batch.add_result("w", finish_one)
    summary = batch.summary()
    assert summary["state"] == "finished" and summary["gone"] == 1 and summary["failed"] == 0
    assert batch.retry_failed() == 0                               # gone tracks aren't retried
    assert plan_import(db, list(batch.results().values())).gone == 1


def test_auto_import_only_imports_finished_auto_batches(tmp_path):
    db, queue = WritableDB(), Queue(tmp_path)
    for n in (1, 2):
        db.add_movie(n, added_at=1, stream_created_at=1)
    manual = queue.create("mine", select_jobs(db, Filter(items=[1])), {"name": "full"}, "", "t")
    auto = queue.create("auto", select_jobs(db, Filter(items=[2])), {"name": "full"}, "", "t", auto=True)
    finish(manual)
    settings, now = AutoSettings(import_=True), time.time()
    assert import_finished(db, queue, settings, now=now, log=lambda _t: None) == []   # auto batch not finished
    finish(auto)
    done = import_finished(db, queue, settings, now=now, log=lambda _t: None)
    assert [d["batch"] for d in done] == [auto.id] and done[0]["verified"] == 1
    assert auto.imported and not manual.imported
    assert db.backups == 1 and settings.last_backup == now
    # a second import the same day doesn't back up again
    third = queue.create("auto", select_jobs(db, Filter(items=[1]), skip=set()), {"name": "full"}, "", "t", auto=True)
    finish(third)
    import_finished(db, queue, settings, now=now + 60, log=lambda _t: None)
    assert db.backups == 1 and third.imported
    rows = {r["id"]: r["extra_data"] for r in db.query("SELECT id, extra_data FROM media_streams")}
    assert "ln:loudness" in rows[2] and not rows[1]


def test_auto_settings_round_trip_and_off_keeps_history(tmp_path):
    save_auto(tmp_path, AutoSettings(queue=True, import_=True, interval_hours=2, libraries=[1], last_scan=5))
    settings = load_auto(tmp_path)
    assert settings.queue and settings.import_ and settings.interval_hours == 2 and settings.libraries == [1]
    assert json.loads((tmp_path / "auto.json").read_text())["import"] is True
    assert settings.due(now=5 + 2 * 3600) and not settings.due(now=5 + 3600)


def test_parse_hours():
    assert parse_hours("6h") == 6 and parse_hours("30m") == 0.5 and parse_hours("1d") == 24 and parse_hours("3") == 3
    with pytest.raises(ValueError):
        parse_hours("5m")
    with pytest.raises(ValueError):
        parse_hours("soon")


def test_title_filter(tmp_path):
    db = FakeDB()
    db.add_movie(1, added_at=1, stream_created_at=1)
    db.add_movie(2, added_at=1, stream_created_at=1)
    assert [j["item_id"] for j in select_jobs(db, Filter(text="movie 2"))] == [2]
    assert [j["item_id"] for j in select_jobs(db, Filter(text="/movies/1."))] == [1]
    assert select_jobs(db, Filter(text="it's")) == []

"""Manager lifecycle and both engines, with the real download engines stubbed."""
from pathlib import Path

import pytest

import jobs
import segmented


@pytest.fixture
def mgr(monkeypatch):
    # the scheduler thread would launch queued jobs behind the test's back
    monkeypatch.setattr(jobs.Manager, "_pump", lambda self: None)
    return jobs.Manager()


class SpyEngine:
    def __init__(self):
        self.paused = False
        self.canceled = None

    def pause(self):
        self.paused = True

    def cancel(self, delete=True):
        self.canceled = delete


def fake_engine(monkeypatch, *, total=1000, filename="clip.mp4", done=1000,
                complete=True, error=None, probe_error=None, updates=()):
    made = []

    class Fake:
        def __init__(self, url, dest, connections=8, headers=None,
                     on_update=None, speed_limit_kbps=0):
            self.url, self.dest = url, Path(dest)
            self.connections, self.headers = connections, headers
            self.speed_limit_kbps = speed_limit_kbps
            self.on_update = on_update
            self.journal = self.dest.with_suffix(self.dest.suffix + ".grab")
            self._threads = []          # nothing to wait on: the run loop exits at once
            self.error = error
            self.done_bytes = done
            self.complete = complete
            self.started = False
            made.append(self)

        def probe(self):
            if probe_error:
                raise probe_error
            return {"total": total, "resumable": True, "content_type": "video/mp4",
                    "filename": filename}

        def start(self):
            self.started = True
            for u in updates:
                self.on_update(u)

    monkeypatch.setattr(jobs.segmented, "SegmentedDownload", Fake)
    return made


def update(done=0, total=0, speed=0.0, eta=None, chunks=()):
    return {"done": done, "total": total, "speed": speed, "eta": eta,
            "chunks": list(chunks), "final": False, "error": None}


# ---------------------------------------------------------------- job state

def test_add_puts_the_job_in_the_list(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4")

    assert mgr.get(job.id) is job
    assert [j["id"] for j in mgr.list()] == [job.id]
    assert job.status == "queued"
    assert job.done == 0 and job.error is None


def test_list_keeps_insertion_order(mgr):
    ids = [mgr.add(url=f"http://x/{i}.mp4", kind="direct").id for i in range(4)]
    assert [j["id"] for j in mgr.list()] == ids


def test_snapshot_shape(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct", title="A", filename="a.mp4")
    job.done, job.total = 25, 200
    snap = job.snapshot()

    assert snap["percent"] == 12.5
    assert snap["title"] == "A"
    assert snap["kind"] == "direct"
    assert set(snap) == {
        "id", "url", "kind", "title", "status", "phase", "done", "total",
        "percent", "speed", "eta", "chunks", "error", "path", "filename",
        "selector", "added_at"}


def test_snapshot_percent_is_zero_without_a_total(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job.done = 500
    assert job.snapshot()["percent"] == 0


def test_pause_then_resume(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job._engine = SpyEngine()

    mgr.pause(job.id)
    assert job.status == "paused"
    assert job._cancel.is_set()
    assert job._engine.paused

    mgr.resume(job.id)
    assert job.status == "queued"
    assert not job._cancel.is_set()


def test_pause_works_on_a_running_job(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job.status = "running"
    mgr.pause(job.id)
    assert job.status == "paused"


@pytest.mark.parametrize("status", ["done", "canceled", "error", "paused"])
def test_pause_ignores_finished_jobs(mgr, status):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job.status = status
    mgr.pause(job.id)
    assert job.status == status


def test_resume_clears_a_previous_error(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job.status, job.error = "error", "HTTP 403 Forbidden"
    job._cancel.set()

    mgr.resume(job.id)
    assert job.status == "queued"
    assert job.error is None
    assert not job._cancel.is_set()


@pytest.mark.parametrize("status", ["done", "running", "queued", "canceled"])
def test_resume_ignores_jobs_that_are_not_stopped(mgr, status):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job.status = status
    mgr.resume(job.id)
    assert job.status == status


def test_cancel_stops_the_engine_and_deletes(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job._engine = SpyEngine()

    mgr.cancel(job.id)
    assert job.status == "canceled"
    assert job._cancel.is_set()
    assert job._engine.canceled is True
    assert mgr.get(job.id) is job          # cancelled, still listed


def test_cancel_can_keep_the_partial_file(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job._engine = SpyEngine()
    mgr.cancel(job.id, delete=False)
    assert job._engine.canceled is False


def test_remove_takes_it_off_the_list(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job._engine = SpyEngine()

    mgr.remove(job.id)
    assert mgr.get(job.id) is None
    assert mgr.list() == []
    assert job._engine.canceled is False    # the bytes on disk are kept


def test_remove_with_delete_file(mgr):
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    job._engine = SpyEngine()
    mgr.remove(job.id, delete_file=True)
    assert job._engine.canceled is True


def test_clear_finished_keeps_live_jobs(mgr):
    keep = {}
    for status in ("done", "canceled", "running", "queued", "paused", "error"):
        keep[status] = mgr.add(url=f"http://x/{status}.mp4", kind="direct")
        keep[status].status = status

    mgr.clear_finished()
    left = {j["status"] for j in mgr.list()}
    assert left == {"running", "queued", "paused", "error"}
    assert mgr.get(keep["done"].id) is None
    assert mgr.get(keep["canceled"].id) is None


@pytest.mark.parametrize("call", ["pause", "resume", "cancel", "remove"])
def test_unknown_id_is_a_no_op(mgr, call):
    getattr(mgr, call)("nosuchjob")
    assert mgr.list() == []


def test_job_defaults_come_from_the_config(mgr):
    import config
    job = mgr.add(url="http://x/a.mp4", kind="direct")
    assert job.outdir == config.CFG["download_dir"]
    assert job.title == "http://x/a.mp4"
    assert job.headers == {}


# ---------------------------------------------------------------- scheduler

def test_pump_respects_max_active_jobs(monkeypatch):
    from conftest import wait_until

    launched = []

    def launch(self, job):
        job.status = "running"
        launched.append(job.id)

    monkeypatch.setattr(jobs.Manager, "_launch", launch)
    monkeypatch.setitem(jobs.config.CFG, "max_active_jobs", 2)

    m = jobs.Manager()
    ids = [m.add(url=f"http://x/{i}.mp4", kind="direct").id for i in range(5)]

    assert wait_until(lambda: len(launched) >= 2, timeout=5)
    assert launched == ids[:2]

    m.jobs[ids[0]].status = "done"          # a slot frees up
    assert wait_until(lambda: len(launched) >= 3, timeout=5)
    assert launched == ids[:3]


# ---------------------------------------------------------------- direct engine

def test_direct_job_completes(mgr, monkeypatch, tmp_path):
    made = fake_engine(monkeypatch, total=1000, done=1000)
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)

    assert job.status == "done"
    assert job.total == 1000 and job.done == 1000
    assert job.path == str(tmp_path / "a.mp4")
    assert job.error is None
    assert made[0].started


def test_direct_job_names_the_file_from_the_probe(mgr, monkeypatch, tmp_path):
    made = fake_engine(monkeypatch, filename="from-server.mp4")
    job = mgr.add(url="http://x/download", kind="direct", outdir=str(tmp_path))

    mgr._run_direct(job)

    assert job.filename == "from-server.mp4"
    assert made[0].dest == tmp_path / "from-server.mp4"
    assert made[0].journal == tmp_path / "from-server.mp4.grab"
    assert job.path == str(tmp_path / "from-server.mp4")


def test_direct_job_with_an_unknown_length_finishes(mgr, monkeypatch, tmp_path):
    """total 0 used to fall straight through to the error branch."""
    fake_engine(monkeypatch, total=0, done=4321, complete=True)
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)

    assert job.status == "done"
    assert job.total == 4321
    assert job.done == 4321
    assert job.error is None


def test_direct_job_surfaces_the_engine_error(mgr, monkeypatch, tmp_path):
    fake_engine(monkeypatch, done=12, complete=False,
                error="HTTP 403 Forbidden — the server refused this link.")
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)

    assert job.status == "error"
    assert "403" in job.error


def test_direct_job_has_a_fallback_error(mgr, monkeypatch, tmp_path):
    fake_engine(monkeypatch, done=12, complete=False, error=None)
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)

    assert job.status == "error"
    assert job.error == "Transfer stopped before the file was complete"


def test_direct_job_reports_a_refused_probe(mgr, monkeypatch, tmp_path):
    fake_engine(monkeypatch,
                probe_error=segmented.TransferError("HTTP 404 Not Found — that URL is gone."))
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)

    assert job.status == "error"
    assert "that URL is gone" in job.error


def test_direct_job_stays_quiet_when_cancelled(mgr, monkeypatch, tmp_path):
    fake_engine(monkeypatch, complete=False, error="boom")
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))
    mgr.cancel(job.id)

    mgr._run_direct(job)

    assert job.status == "canceled"
    assert job.error is None


def test_direct_progress_reaches_the_snapshot(mgr, monkeypatch, tmp_path):
    chunks = [{"start": 0, "size": 500, "pos": 200}]
    # left unfinished so the last progress report is what the snapshot still shows
    fake_engine(monkeypatch, done=200, complete=False, error="stalled", updates=[
        update(done=200, total=1000, speed=4096.0, eta=7, chunks=chunks)])
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)
    snap = job.snapshot()

    assert (snap["done"], snap["total"]) == (200, 1000)
    assert snap["percent"] == 20.0
    assert snap["speed"] == 4096
    assert snap["eta"] == 7
    assert snap["chunks"] == chunks


def test_direct_update_without_a_total_keeps_the_probed_one(mgr, monkeypatch,
                                                            tmp_path):
    fake_engine(monkeypatch, total=900, done=300, complete=False, error="stalled",
                updates=[update(done=300, total=0, speed=1.0)])
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)
    assert job.total == 900


def test_direct_job_squares_up_the_numbers_when_done(mgr, monkeypatch, tmp_path):
    fake_engine(monkeypatch, total=1000, done=1000,
                updates=[update(done=980, total=1000, speed=2048.0, eta=1)])
    job = mgr.add(url="http://x/a.mp4", kind="direct", filename="a.mp4",
                  outdir=str(tmp_path))

    mgr._run_direct(job)

    assert (job.done, job.speed, job.eta) == (1000, 0, 0)
    assert job.snapshot()["percent"] == 100.0


# ---------------------------------------------------------------- stream engine

def stub_download(monkeypatch, fn):
    calls = []

    def download(url, selector, outdir, cfg, hook, filename=None,
                 audio_only=False, note=None):
        calls.append({"url": url, "selector": selector, "outdir": outdir,
                      "filename": filename, "audio_only": audio_only})
        return fn(hook, note)

    monkeypatch.setattr(jobs.ytb, "download", download)
    return calls


def test_stream_job_completes(mgr, monkeypatch, tmp_path):
    path = str(tmp_path / "Clip [abc].mp4")
    calls = stub_download(monkeypatch, lambda hook, note: path)
    job = mgr.add(url="http://site/watch", kind="stream", selector="137+251",
                  outdir=str(tmp_path))

    mgr._run_stream(job)

    assert job.status == "done"
    assert job.path == path
    assert job.filename == "Clip [abc].mp4"
    assert job.phase == ""
    assert calls[0]["selector"] == "137+251"


def test_stream_progress_hook_tracks_fragments(mgr, monkeypatch, tmp_path):
    def run(hook, note):
        hook({"status": "downloading", "downloaded_bytes": 30,
              "total_bytes": 100, "speed": 512.0, "eta": 3,
              "fragment_index": 3, "fragment_count": 10})
        return str(tmp_path / "x.mp4")

    stub_download(monkeypatch, run)
    job = mgr.add(url="http://site/watch", kind="stream", outdir=str(tmp_path))

    mgr._run_stream(job)

    assert job.chunks == jobs._fragment_lanes(3, 10)
    assert job.done == 100          # done is squared up with total on success
    assert job.total == 100


def test_stream_progress_hook_uses_one_lane_without_fragments(mgr, monkeypatch,
                                                              tmp_path):
    seen = {}

    def run(hook, note):
        hook({"status": "downloading", "downloaded_bytes": 40,
              "total_bytes_estimate": 80, "speed": 1.0})
        seen["chunks"] = list(job.chunks)
        seen["done"] = job.done
        return str(tmp_path / "x.mp4")

    stub_download(monkeypatch, run)
    job = mgr.add(url="http://site/watch", kind="stream", outdir=str(tmp_path))

    mgr._run_stream(job)

    assert seen["done"] == 40
    assert seen["chunks"] == jobs._single_lane(40, 80)


def test_stream_phases(mgr, monkeypatch, tmp_path):
    phases = []

    def run(hook, note):
        note("retrying via the android player")
        phases.append(job.phase)
        hook({"status": "finished"})
        phases.append(job.phase)
        hook({"postprocessor": "FFmpegExtractAudio", "status": "started"})
        phases.append(job.phase)
        return str(tmp_path / "x.mp3")

    stub_download(monkeypatch, run)
    job = mgr.add(url="http://site/watch", kind="stream", outdir=str(tmp_path),
                  audio_only=True)

    mgr._run_stream(job)

    assert phases == ["retrying via the android player", "merging tracks",
                      "extractaudio"]
    assert job.phase == ""          # cleared once the file is on disk


def test_stream_cancel_is_not_an_error(mgr, monkeypatch, tmp_path):
    def run(hook, note):
        hook({"status": "downloading", "downloaded_bytes": 1})   # raises Cancelled
        raise AssertionError("the hook should have aborted the download")

    stub_download(monkeypatch, run)
    job = mgr.add(url="http://site/watch", kind="stream", outdir=str(tmp_path))
    mgr.cancel(job.id)

    mgr._run_stream(job)

    assert job.status == "canceled"
    assert job.error is None


def test_stream_failure_is_reported(mgr, monkeypatch, tmp_path):
    def run(hook, note):
        raise RuntimeError("Requested format is not available")

    stub_download(monkeypatch, run)
    job = mgr.add(url="http://site/watch", kind="stream", outdir=str(tmp_path))

    mgr._run_stream(job)

    assert job.status == "error"
    assert job.error == "Requested format is not available"
    assert job.phase == ""


def test_stream_failure_is_swallowed_after_a_cancel(mgr, monkeypatch, tmp_path):
    def run(hook, note):
        raise RuntimeError("socket closed")

    stub_download(monkeypatch, run)
    job = mgr.add(url="http://site/watch", kind="stream", outdir=str(tmp_path))
    mgr.cancel(job.id)

    mgr._run_stream(job)

    assert job.status == "canceled"
    assert job.error is None


# ---------------------------------------------------------------- lane maths

def test_fragment_lanes_fill_left_to_right():
    lanes = jobs._fragment_lanes(4, 8)
    assert len(lanes) == 8
    assert [lane["pos"] for lane in lanes] == [1, 1, 1, 1, 0, 0, 0, 0]


def test_fragment_lanes_never_divide_by_zero():
    assert len(jobs._fragment_lanes(0, 1)) == 8
    assert all(lane["size"] >= 1 for lane in jobs._fragment_lanes(0, 1))


def test_single_lane_splits_the_bar():
    lanes = jobs._single_lane(400, 800)
    assert len(lanes) == 8
    assert sum(lane["pos"] for lane in lanes) == 400
    assert lanes[0]["pos"] == 100 and lanes[-1]["pos"] == 0

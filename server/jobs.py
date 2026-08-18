"""Queue and lifecycle for download jobs."""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

import config
import segmented
import ytdlp_bridge as ytb


class Job:
    def __init__(self, url, kind, title=None, selector=None, filename=None,
                 outdir=None, headers=None, audio_only=False):
        self.id = uuid.uuid4().hex[:10]
        self.url = url
        self.kind = kind                    # "direct" | "stream"
        self.title = title or url
        self.selector = selector
        self.filename = filename
        self.outdir = outdir or config.CFG["download_dir"]
        self.headers = headers or {}
        self.audio_only = audio_only

        self.status = "queued"              # queued|running|paused|done|error|canceled
        self.done = 0
        self.total = 0
        self.speed = 0.0
        self.eta = None
        self.chunks = []
        self.error = None
        self.path = None
        self.phase = ""                     # "merging", "converting", ...
        self.added_at = time.time()

        self._engine = None                 # SegmentedDownload for direct jobs
        self._cancel = threading.Event()
        self._thread = None

    def snapshot(self):
        pct = (self.done / self.total * 100) if self.total else 0
        return {
            "id": self.id, "url": self.url, "kind": self.kind,
            "title": self.title, "status": self.status, "phase": self.phase,
            "done": self.done, "total": self.total, "percent": round(pct, 1),
            "speed": round(self.speed), "eta": self.eta,
            "chunks": self.chunks, "error": self.error, "path": self.path,
            "filename": self.filename, "selector": self.selector,
            "added_at": self.added_at,
        }


class Manager:
    def __init__(self):
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._pump, daemon=True).start()

    # ---------- public ----------

    def add(self, **kw) -> Job:
        job = Job(**kw)
        with self._lock:
            self.jobs[job.id] = job
            self.order.append(job.id)
        return job

    def list(self):
        return [self.jobs[i].snapshot() for i in self.order if i in self.jobs]

    def get(self, jid) -> Job | None:
        return self.jobs.get(jid)

    def pause(self, jid):
        j = self.jobs.get(jid)
        if not j or j.status not in ("running", "queued"):
            return
        j.status = "paused"
        j._cancel.set()
        if j._engine:
            j._engine.pause()

    def resume(self, jid):
        j = self.jobs.get(jid)
        if not j or j.status not in ("paused", "error"):
            return
        j.error = None
        j._cancel.clear()
        j.status = "queued"

    def cancel(self, jid, delete=True):
        j = self.jobs.get(jid)
        if not j:
            return
        j.status = "canceled"
        j._cancel.set()
        if j._engine:
            j._engine.cancel(delete=delete)

    def remove(self, jid, delete_file=False):
        self.cancel(jid, delete=delete_file)
        with self._lock:
            self.jobs.pop(jid, None)
            if jid in self.order:
                self.order.remove(jid)

    def clear_finished(self):
        for jid in list(self.order):
            if self.jobs.get(jid) and self.jobs[jid].status in ("done", "canceled"):
                self.remove(jid)

    # ---------- scheduler ----------

    def _pump(self):
        while True:
            active = sum(1 for j in self.jobs.values() if j.status == "running")
            slots = config.CFG.get("max_active_jobs", 3) - active
            if slots > 0:
                for jid in self.order:
                    j = self.jobs.get(jid)
                    if j and j.status == "queued":
                        self._launch(j)
                        slots -= 1
                        if slots <= 0:
                            break
            time.sleep(0.5)

    def _launch(self, job: Job):
        job.status = "running"
        target = self._run_direct if job.kind == "direct" else self._run_stream
        job._thread = threading.Thread(target=target, args=(job,), daemon=True)
        job._thread.start()

    # ---------- engines ----------

    def _run_direct(self, job: Job):
        try:
            def on_update(u):
                job.done = u["done"]
                job.total = u["total"] or job.total
                job.speed = u["speed"]
                job.eta = u["eta"]
                job.chunks = u["chunks"]

            eng = segmented.SegmentedDownload(
                job.url,
                Path(job.outdir) / (job.filename or "download.bin"),
                connections=config.CFG.get("connections", 8),
                headers=job.headers,
                on_update=on_update,
                speed_limit_kbps=config.CFG.get("speed_limit_kbps", 0),
            )
            job._engine = eng
            meta = eng.probe()
            job.total = meta["total"]
            if not job.filename:
                job.filename = meta["filename"]
                eng.dest = Path(job.outdir) / job.filename
                eng.journal = eng.dest.with_suffix(eng.dest.suffix + ".grab")
            eng.start()

            while any(t.is_alive() for t in eng._threads):
                if job._cancel.is_set():
                    return
                time.sleep(0.3)

            if job._cancel.is_set():
                return
            if eng.complete:
                job.total = job.total or eng.done_bytes   # unknown-length stream
                job.status, job.path = "done", str(eng.dest)
                job.done, job.speed, job.eta = job.total, 0, 0
            else:
                job.status = "error"
                job.error = eng.error or "Transfer stopped before the file was complete"
        except Exception as e:                       # noqa: BLE001
            if not job._cancel.is_set():
                job.status, job.error = "error", str(e)

    def _run_stream(self, job: Job):
        try:
            def hook(d):
                if job._cancel.is_set():
                    raise ytb.Cancelled()
                st = d.get("status")
                if st == "downloading":
                    job.done = d.get("downloaded_bytes") or 0
                    job.total = (d.get("total_bytes")
                                 or d.get("total_bytes_estimate") or job.total)
                    job.speed = d.get("speed") or 0
                    job.eta = d.get("eta")
                    frag_i, frag_n = d.get("fragment_index"), d.get("fragment_count")
                    if frag_n:
                        job.phase = f"fragment {frag_i or 0}/{frag_n}"
                        job.chunks = _fragment_lanes(frag_i or 0, frag_n)
                    elif job.total:
                        job.chunks = _single_lane(job.done, job.total)
                elif st == "finished":
                    job.phase = "merging tracks"
                    job.speed = 0
                elif d.get("postprocessor"):
                    job.phase = d["postprocessor"].replace("FFmpeg", "").lower()

            def note(msg):
                job.phase = msg

            path = ytb.download(job.url, job.selector, job.outdir, config.CFG,
                                hook, filename=job.filename,
                                audio_only=job.audio_only, note=note)
            if job._cancel.is_set():
                return
            job.status, job.path, job.phase = "done", path, ""
            job.speed, job.eta = 0, 0
            if job.total:
                job.done = job.total
            if path:
                job.filename = Path(path).name
        except ytb.Cancelled:
            pass
        except Exception as e:                       # noqa: BLE001
            if not job._cancel.is_set():
                job.status, job.error, job.phase = "error", str(e), ""


def _fragment_lanes(done_frags, total_frags, lanes=8):
    per = max(1, total_frags / lanes)
    out = []
    for i in range(lanes):
        start = i * per
        filled = min(per, max(0, done_frags - start))
        out.append({"start": int(start), "size": int(per), "pos": int(filled)})
    return out


def _single_lane(done, total, lanes=8):
    per = total / lanes
    out = []
    for i in range(lanes):
        start = i * per
        out.append({"start": int(start), "size": int(per),
                    "pos": int(min(per, max(0, done - start)))})
    return out


MANAGER = Manager()

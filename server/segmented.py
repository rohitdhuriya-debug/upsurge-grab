"""Multi-connection range downloader.

Splits one file across N HTTP Range requests writing into a single
pre-allocated sparse file, so there is no merge pass at the end.
Chunk offsets are journalled to disk, which is what makes resume work
across a daemon restart.
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path

import requests

CHUNK_READ = 256 * 1024
MAX_RETRIES = 5            # per chunk, counted from the last byte of progress
RETRY_STATUS = (408, 429)  # the only 4xx worth waiting out
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


class TransferError(Exception):
    """The server refused the transfer — a verdict, not a hiccup to retry."""


@dataclass
class _Retry:
    """Per-chunk retry budget. `mark` is the byte count at the last failure, so
    a chunk that keeps moving keeps earning fresh attempts."""
    attempts: int = 0
    backoff: int = 1
    mark: int = -1


@dataclass
class Chunk:
    start: int
    end: int      # inclusive
    pos: int      # bytes already written for this chunk

    @property
    def size(self) -> int:
        return self.end - self.start + 1

    @property
    def complete(self) -> bool:
        # an unknown-length chunk is planned as (0, -1): empty on paper but not
        # finished, so it must not read as complete before the stream has run
        return self.end >= self.start and self.pos >= self.size


class SegmentedDownload:
    def __init__(self, url, dest, connections=8, headers=None,
                 on_update=None, speed_limit_kbps=0):
        self.url = url
        self.dest = Path(dest)
        self.journal = self.dest.with_suffix(self.dest.suffix + ".grab")
        self.connections = max(1, int(connections))
        self.headers = {"User-Agent": UA, **(headers or {})}
        self.on_update = on_update or (lambda *_: None)
        self.speed_limit = speed_limit_kbps * 1024

        self.total = 0
        self.chunks: list[Chunk] = []
        self.resumable = False
        self.error = None
        self.failed = False        # sticky: a fatal error, not a retried blip
        self.discarded = False     # cancelled with the file deleted

        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_report = 0.0
        self._window = []          # (timestamp, bytes) for speed averaging

    # ---------- discovery ----------

    def probe(self):
        """Learn the real size and whether ranges work.

        A one-byte ranged GET is the authoritative test: a 206 with
        Content-Range gives the true total and proves range support in a
        single round trip. HEAD is only a fallback, because plenty of CDNs
        answer HEAD with the redirect's length instead of the file's.
        """
        r = None
        try:
            r = requests.get(self.url, headers={**self.headers, "Range": "bytes=0-0"},
                             stream=True, allow_redirects=True, timeout=25)
            r.close()
        except requests.RequestException:
            pass

        cr = r.headers.get("content-range") if r is not None else None
        if r is not None and r.status_code == 206 and cr and "/" in cr:
            total = cr.rsplit("/", 1)[1]
            if total.isdigit():
                self.url = r.url                    # pin the resolved URL
                self.total = int(total)
                self.resumable = True
                return self._meta(r)

        # No 206 — fall back to HEAD, then to an unranged GET.
        h = requests.head(self.url, headers=self.headers,
                          allow_redirects=True, timeout=20)
        if h.status_code >= 400 or "content-length" not in h.headers:
            h = requests.get(self.url, headers=self.headers, stream=True,
                             allow_redirects=True, timeout=25)
            h.close()

        # An error page carries a Content-Length too. Taking it as the file
        # size pre-allocates a few hundred bytes and pins the job at 0% forever.
        if not 200 <= h.status_code < 300:
            raise TransferError(status_text(h.status_code, h.reason))

        self.url = h.url
        self.total = int(h.headers.get("content-length") or 0)
        self.resumable = h.headers.get("accept-ranges", "").lower() == "bytes"
        return self._meta(h)

    def _meta(self, r):
        return {
            "total": self.total,
            "resumable": self.resumable,
            "content_type": r.headers.get("content-type", ""),
            "filename": _filename_from(r),
        }

    # ---------- planning ----------

    def _plan(self):
        if self.journal.exists():
            try:
                saved = json.loads(self.journal.read_text())
                if saved.get("url_total") == self.total and self.dest.exists():
                    self.chunks = [Chunk(**c) for c in saved["chunks"]]
                    return
            except (json.JSONDecodeError, OSError, TypeError):
                pass

        n = self.connections if (self.resumable and self.total > 2 * 1024 * 1024) else 1
        if not self.total:
            n = 1
        span = (self.total // n) if self.total else 0
        self.chunks = []
        for i in range(n):
            start = i * span
            end = (self.total - 1) if i == n - 1 else (start + span - 1)
            self.chunks.append(Chunk(start, end, 0))

        self.dest.parent.mkdir(parents=True, exist_ok=True)
        with open(self.dest, "wb") as f:
            if self.total:
                f.truncate(self.total)
        self._journal()

    def _journal(self):
        # _watch keeps reporting until the last worker notices the stop, and each
        # report rewrites this file — after a cancel that would put the journal
        # back next to a deleted download and leave it there for good
        if self.discarded:
            return
        try:
            self.journal.write_text(json.dumps({
                "url_total": self.total,
                "chunks": [asdict(c) for c in self.chunks],
            }))
        except OSError:
            pass

    # ---------- transfer ----------

    def start(self):
        if not self.total:
            self.probe()
        self._plan()
        self._stop.clear()
        self._threads = []
        for i, ch in enumerate(self.chunks):
            if ch.complete:
                continue
            t = threading.Thread(target=self._worker, args=(i,), daemon=True)
            t.start()
            self._threads.append(t)
        threading.Thread(target=self._watch, daemon=True).start()

    def _fail(self, msg: str):
        # stop the siblings too, otherwise they keep hammering a dead URL
        self.error, self.failed = msg, True
        self._stop.set()

    def _worker(self, idx: int):
        ch = self.chunks[idx]
        state = _Retry()
        while not self._stop.is_set() and not ch.complete:
            try:
                hdrs = dict(self.headers)
                if self._can_resume:
                    hdrs["Range"] = f"bytes={ch.start + ch.pos}-{ch.end}"
                with requests.get(self.url, headers=hdrs, stream=True, timeout=30) as r:
                    r.raise_for_status()
                    with open(self.dest, "r+b") as f:
                        f.seek(ch.start + ch.pos)
                        for block in r.iter_content(CHUNK_READ):
                            if self._stop.is_set():
                                return
                            if not block:
                                continue
                            f.write(block)
                            with self._lock:
                                ch.pos += len(block)
                                self._window.append((time.time(), len(block)))
                            self._throttle()
                            if ch.pos >= ch.size and self.total:
                                return
                if not self.total:      # unknown length, single stream ends here
                    ch.end = ch.pos - 1
                    return
                # the body ended before the chunk did. No exception was raised,
                # so this path has to be counted too or it spins as a hot loop.
                if self._retry_or_fail(ch, state, "server closed the connection "
                                                  "before the chunk was complete"):
                    return
            except requests.RequestException as e:
                if self._stop.is_set():
                    return
                code = e.response.status_code if e.response is not None else None
                # a 4xx is the server's answer, not a hiccup — retrying a 403 or
                # 404 forever is what left dead jobs pinned at "running 0%"
                if code and 400 <= code < 500 and code not in RETRY_STATUS:
                    self._fail(status_text(code, e.response.reason))
                    return
                if self._retry_or_fail(ch, state, transport_text(e)):
                    return

    @property
    def _can_resume(self) -> bool:
        """Whether a retry can ask for the bytes it is missing. Without a range
        the server replays from zero while the file cursor sits mid-chunk."""
        return bool(self.resumable and self.total)

    def _retry_or_fail(self, ch, state, reason: str) -> bool:
        """True when the worker must stop — either because resuming would
        corrupt the file, or because the retry budget is spent."""
        if ch.pos and not self._can_resume:
            # already wrote bytes and cannot ask for the rest: a retry would
            # write a second copy over the first
            self._fail(f"Connection dropped and this server cannot resume: {reason}")
            return True
        if ch.pos > state.mark:             # progress since the last failure
            state.attempts, state.backoff = 0, 1
        state.mark, state.attempts = ch.pos, state.attempts + 1
        if state.attempts > MAX_RETRIES:
            self._fail(f"Gave up after {MAX_RETRIES} retries: {reason}")
            return True
        self.error = reason
        time.sleep(min(state.backoff, 15))
        state.backoff *= 2
        return False

    def _throttle(self):
        if not self.speed_limit:
            return
        now = time.time()
        recent = sum(b for t, b in self._window if now - t < 1.0)
        if recent > self.speed_limit / max(1, len(self._threads)):
            time.sleep(0.05)

    def _watch(self):
        while any(t.is_alive() for t in self._threads):
            self._report()
            time.sleep(0.4)
        self._report(final=True)
        if self.complete:
            self.journal.unlink(missing_ok=True)

    def _report(self, final=False):
        self._journal()
        now = time.time()
        with self._lock:
            self._window = [(t, b) for t, b in self._window if now - t < 3.0]
            moved = sum(b for _, b in self._window)
        span = 3.0 if self._window else 1.0
        speed = moved / span
        remaining = max(0, self.total - self.done_bytes)
        self.on_update({
            "done": self.done_bytes,
            "total": self.total,
            "speed": speed,
            "eta": int(remaining / speed) if speed > 1 else None,
            "chunks": [{"start": c.start, "size": c.size, "pos": c.pos}
                       for c in self.chunks],
            "final": final,
            "error": self.error,
        })

    @property
    def done_bytes(self) -> int:
        return sum(c.pos for c in self.chunks)

    @property
    def complete(self) -> bool:
        # with no Content-Length there is nothing to compare against: the
        # transfer is done once its single stream ended without failing
        if self.total:
            return self.done_bytes >= self.total
        return self.done_bytes > 0 and not self.failed

    # ---------- control ----------

    def pause(self):
        self._stop.set()

    def cancel(self, delete=True):
        self.discarded = delete
        self._stop.set()
        time.sleep(0.3)
        if delete:
            self.dest.unlink(missing_ok=True)
            self.journal.unlink(missing_ok=True)


def transport_text(exc) -> str:
    """requests wraps urllib3 wraps socket, and the readable part is at the
    bottom. Pull out the host and say what actually went wrong."""
    msg = str(exc)
    host = (re.search(r"host='([^']+)'", msg) or [None, ""])[1] or "that host"
    if re.search(r"NameResolution|nodename nor servname|Name or service not known"
                 r"|getaddrinfo failed", msg):
        return f"Could not find {host} — check the address"
    if "Connection refused" in msg or "NewConnectionError" in msg:
        return f"{host} refused the connection"
    if re.search(r"timed out|ReadTimeout|ConnectTimeout", msg):
        return f"{host} stopped responding"
    if "SSL" in msg or "CERTIFICATE_VERIFY_FAILED" in msg:
        return f"The security certificate for {host} could not be verified"
    return msg.split("\n")[0][:200]


def status_text(code: int, reason: str | None) -> str:
    msg = f"HTTP {code} {reason or ''}".strip()
    if code in (401, 403):
        return (f"{msg} — the server refused this link. It may have expired, or "
                "it may only work with the cookies of the page it came from.")
    if code == 404:
        return f"{msg} — that URL is gone."
    return msg


def _filename_from(resp) -> str:
    cd = resp.headers.get("content-disposition", "")
    if "filename=" in cd:
        name = _safe_component(cd.split("filename=")[-1].strip().strip('"; '))
        if name:
            return name
    from urllib.parse import urlparse, unquote
    tail = _safe_component(unquote(urlparse(resp.url).path.rsplit("/", 1)[-1]))
    return tail or "download.bin"


def _safe_component(name: str) -> str:
    # this becomes a filename under download_dir, so a hostile server sending
    # Content-Disposition: filename="../../../etc/x" must not climb out of it.
    # drop every separator and control char, then any leading dots left of ".."
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ")
    return name[:180]

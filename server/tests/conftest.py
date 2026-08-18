"""Shared fixtures. Everything here stays on loopback — no test touches the network.

config.py reads GRAB_HOME and builds CFG at import time, so the environment has to
be redirected at module scope: by the time a fixture runs the daemon modules are
already imported and it would be too late.
"""
import json
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVER_DIR = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- offline guard
# The daemon exists to talk to the internet, so "these tests do not" has to be
# enforced rather than intended: a stray real URL in a fixture would otherwise
# pass quietly on a connected machine and hang on a disconnected one.
LOOPBACK = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::", "", None}


def _hostname(address):
    host = address[0] if isinstance(address, tuple) and address else None
    return host.decode() if isinstance(host, bytes) else host


def _loopback_only(real):
    def guarded(self, address, *args, **kw):
        host = _hostname(address)
        if self.family in (socket.AF_INET, socket.AF_INET6) and host not in LOOPBACK:
            raise OSError(f"offline test suite: refused to connect to {host!r}")
        return real(self, address, *args, **kw)
    return guarded


socket.socket.connect = _loopback_only(socket.socket.connect)
socket.socket.connect_ex = _loopback_only(socket.socket.connect_ex)

_real_getaddrinfo = socket.getaddrinfo


def _no_dns(host, *args, **kw):
    if host not in LOOPBACK and not str(host).startswith("127."):
        raise socket.gaierror(f"offline test suite: refused to resolve {host!r}")
    return _real_getaddrinfo(host, *args, **kw)


socket.getaddrinfo = _no_dns

SANDBOX = Path(tempfile.mkdtemp(prefix="grab-tests-"))
GRAB_HOME = SANDBOX / "home"
GRAB_HOME.mkdir(parents=True, exist_ok=True)

# seed a config so load() never falls back to ~/Downloads and writes in the real home
(GRAB_HOME / "config.json").write_text(json.dumps({
    "download_dir": str(SANDBOX / "downloads"),
    "port": 0,
}), encoding="utf-8")
os.environ["GRAB_HOME"] = str(GRAB_HOME)

sys.path.insert(0, str(SERVER_DIR))

PAYLOAD = bytes((i * 37 + 11) % 256 for i in range(40000))
# the planner only splits a file when it is over 2 MiB, so range tests need a big one
BIG = (PAYLOAD * 80)[:3 * 1024 * 1024]


@pytest.fixture(scope="session", autouse=True)
def _clean_sandbox():
    yield
    shutil.rmtree(SANDBOX, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _no_real_launches():
    """jobs.MANAGER is built at import time and runs a live scheduler thread, so a
    job created through a route would otherwise be started for real, off-machine."""
    import jobs
    real = jobs.Manager._launch
    jobs.Manager._launch = lambda self, job: setattr(job, "status", "running")
    yield
    jobs.Manager._launch = real


@pytest.fixture
def no_backoff(monkeypatch):
    """Retry tests would sleep ~30s of backoff for real; only sleeping is faked."""
    import segmented
    monkeypatch.setattr(segmented, "time",
                        SimpleNamespace(sleep=lambda *_: None, time=time.time))


def wait_until(pred, timeout=15.0, interval=0.02):
    """Poll until pred() is truthy. Returns the result so callers can assert on it."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = pred()
        if got:
            return got
        time.sleep(interval)
    return pred()


def join_workers(dl, timeout=30.0):
    for t in dl._threads:
        t.join(timeout)
    return dl


# ---------------------------------------------------------------- http fixtures

class _Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):        # keep pytest output readable
        pass

    def handle_one_request(self):
        # a worker that is stopped mid-stream drops the socket; that is normal here
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True

    def _body(self, data):
        try:
            self.wfile.write(data)
        except OSError:
            self.close_connection = True

    def _hangup(self):
        self.close_connection = True
        try:
            self.wfile.flush()
            self.connection.close()
        except OSError:
            pass


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, addr):
        pass


def _file_handler(payload, log, accept_ranges, announce_length, slow):
    class Handler(_Quiet):
        # without a length the end of the body is the close, which is HTTP/1.0's rule
        protocol_version = "HTTP/1.1" if announce_length else "HTTP/1.0"

        def do_HEAD(self):
            self._respond(head=True)

        def do_GET(self):
            self._respond(head=False)

        def _write(self, data):
            if not slow:
                self._body(data)
                return
            for i in range(0, len(data), 64 * 1024):   # dribble it out so pause/cancel land mid-flight
                self._body(data[i:i + 64 * 1024])
                if self.close_connection:
                    return
                time.sleep(slow)

        def _respond(self, head):
            rng = self.headers.get("Range")
            log.append((self.command, rng))
            if accept_ranges and rng and rng.startswith("bytes="):
                first, _, last = rng[len("bytes="):].partition("-")
                start = int(first or 0)
                end = min(int(last) if last else len(payload) - 1, len(payload) - 1)
                part = payload[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range",
                                 f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                if not head:
                    self._write(part)
                return

            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            if accept_ranges:
                self.send_header("Accept-Ranges", "bytes")
            if announce_length:
                self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if not head:
                self._write(payload)
            if not announce_length:
                self.close_connection = True

    return Handler


def _status_handler(code, log):
    page = b"<html><body>Nope.</body></html>"

    class Handler(_Quiet):
        def do_HEAD(self):
            self._respond(head=True)

        def do_GET(self):
            self._respond(head=False)

        def _respond(self, head):
            log.append((self.command, self.headers.get("Range")))
            self.send_response(code)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            if not head:
                self._body(page)

    return Handler


def _flaky_handler(payload, code, log):
    """Answers the probe honestly, then fails every real range request."""
    class Handler(_Quiet):
        def do_HEAD(self):
            self._respond(head=True)

        def do_GET(self):
            self._respond(head=False)

        def _respond(self, head):
            rng = self.headers.get("Range")
            log.append((self.command, rng))
            if rng == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-0/{len(payload)}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", "1")
                self.end_headers()
                if not head:
                    self._body(payload[:1])
                return
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return Handler


def _truncating_handler(payload, log):
    """Chunked, no length, and the socket dies before the terminating chunk."""
    class Handler(_Quiet):
        def do_HEAD(self):
            log.append(("HEAD", self.headers.get("Range")))
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.end_headers()

        def do_GET(self):
            log.append(("GET", self.headers.get("Range")))
            half = payload[:len(payload) // 2]
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self._body(b"%x\r\n" % len(half) + half + b"\r\n")
            self._hangup()

    return Handler


def _interrupting_handler(payload, log, accept_ranges, cut_after, fail_times):
    """Serves the file but hangs up mid-body for the first `fail_times` reads.

    This is the shape a flaky CDN has: the request succeeds, bytes land, and
    then the socket dies. Whether resuming is safe depends entirely on whether
    this server honours Range, which is what makes it worth both ways.
    """
    state = {"failures": 0}

    class Handler(_Quiet):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self):
            self._respond(head=True)

        def do_GET(self):
            self._respond(head=False)

        def _respond(self, head):
            rng = self.headers.get("Range")
            log.append((self.command, rng))
            # probe() opens with a one-byte range; it is not a transfer, so it
            # must not spend the failure budget the real reads are here to test
            probing = rng == "bytes=0-0"

            if accept_ranges and rng and rng.startswith("bytes="):
                first, _, last = rng[len("bytes="):].partition("-")
                start = int(first or 0)
                end = min(int(last) if last else len(payload) - 1, len(payload) - 1)
                part = payload[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                if head:
                    return
                if not probing and state["failures"] < fail_times:
                    state["failures"] += 1
                    self._body(part[:cut_after])
                    self._hangup()
                    return
                self._body(part)
                return

            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            if accept_ranges:
                self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if head:
                return
            if not probing and state["failures"] < fail_times:
                state["failures"] += 1
                self._body(payload[:cut_after])
                self._hangup()
                return
            self._body(payload)

    return Handler


def _short_handler(payload, log, short_by):
    """Promises the whole file, sends less, and closes cleanly every time.

    No exception is raised on the client side — the read just ends — so this is
    the case a retry loop can spin on forever without ever counting an attempt.
    """
    class Handler(_Quiet):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self):
            self._respond(head=True)

        def do_GET(self):
            self._respond(head=False)

        def _respond(self, head):
            rng = self.headers.get("Range")
            log.append((self.command, rng))
            start = 0
            if rng and rng.startswith("bytes="):
                start = int(rng[len("bytes="):].partition("-")[0] or 0)
            part = payload[start:]
            self.send_response(206 if rng else 200)
            if rng:
                self.send_header("Content-Range",
                                 f"bytes {start}-{len(payload) - 1}/{len(payload)}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(part)))
            self.end_headers()
            if not head:
                self._body(part[:max(0, len(part) - short_by)])
            self._hangup()

    return Handler


def _empty_handler(payload, log):
    """Probes honestly, then answers every real range with a valid, empty 206.

    Nothing raises and nothing arrives — the read loop just ends. That is the
    shape that spins a retry loop which only counts attempts on exceptions.
    """
    class Handler(_Quiet):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self):
            self._respond(head=True)

        def do_GET(self):
            self._respond(head=False)

        def _respond(self, head):
            rng = self.headers.get("Range")
            log.append((self.command, rng))
            if rng == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-0/{len(payload)}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", "1")
                self.end_headers()
                if not head:
                    self._body(payload[:1])
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-0/{len(payload)}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", "0")
            self.end_headers()

    return Handler


def _spawn(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def serve():
    """Start throwaway loopback servers on ephemeral ports.

    serve.file(...)     a real ranged file server
    serve.status(403)   an error page that still carries a Content-Length
    serve.flaky(500)    probes fine, then fails every range request
    serve.truncating()  unknown-length body cut off mid-stream
    serve.dropper()     accepts the connection then hangs up without answering
    serve.interrupting()  drops mid-body for the first N reads, then behaves
    serve.short()       promises more bytes than it sends, and closes cleanly
    serve.empty()       valid 206 responses that carry no bytes at all
    """
    started = []

    def _start(handler, name):
        srv = _QuietServer(("127.0.0.1", 0), handler)
        started.append(srv)
        return f"{_spawn(srv)}/{name}"

    def _file(payload=PAYLOAD, accept_ranges=True, announce_length=True,
              name="clip.mp4", slow=0):
        log = []
        url = _start(
            _file_handler(payload, log, accept_ranges, announce_length, slow), name)
        return SimpleNamespace(url=url, log=log, payload=payload)

    def _status(code=403, name="clip.mp4"):
        log = []
        return SimpleNamespace(url=_start(_status_handler(code, log), name), log=log)

    def _flaky(code=500, payload=PAYLOAD, name="clip.mp4"):
        log = []
        url = _start(_flaky_handler(payload, code, log), name)
        return SimpleNamespace(url=url, log=log, payload=payload)

    def _truncating(payload=PAYLOAD, name="clip.mp4"):
        log = []
        url = _start(_truncating_handler(payload, log), name)
        return SimpleNamespace(url=url, log=log, payload=payload)

    def _dropper(name="clip.mp4"):
        log = []

        class Drop(socketserver.BaseRequestHandler):
            def handle(self):
                try:
                    self.request.recv(8192)
                except OSError:
                    pass
                log.append("dropped")
                self.request.close()

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Drop)
        srv.daemon_threads = True
        started.append(srv)
        return SimpleNamespace(url=f"{_spawn(srv)}/{name}", log=log)

    def _interrupting(payload=BIG, accept_ranges=True, cut_after=4096,
                      fail_times=1, name="clip.mp4"):
        log = []
        url = _start(_interrupting_handler(payload, log, accept_ranges,
                                           cut_after, fail_times), name)
        return SimpleNamespace(url=url, log=log, payload=payload)

    def _short(payload=PAYLOAD, short_by=1024, name="clip.mp4"):
        log = []
        url = _start(_short_handler(payload, log, short_by), name)
        return SimpleNamespace(url=url, log=log, payload=payload)

    def _empty(payload=BIG, name="clip.mp4"):
        log = []
        return SimpleNamespace(url=_start(_empty_handler(payload, log), name),
                               log=log, payload=payload)

    yield SimpleNamespace(file=_file, status=_status, flaky=_flaky, empty=_empty,
                          truncating=_truncating, dropper=_dropper,
                          interrupting=_interrupting, short=_short)

    for srv in started:
        srv.shutdown()
        srv.server_close()

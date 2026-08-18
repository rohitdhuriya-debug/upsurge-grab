"""The range downloader, exercised against real loopback HTTP servers."""
import json

import pytest
import requests

import segmented
from conftest import BIG, PAYLOAD, join_workers, wait_until

MB = 1024 * 1024


def engine(tmp_path, url="http://127.0.0.1:1/f.bin", name="f.bin", **kw):
    return segmented.SegmentedDownload(url, tmp_path / name, **kw)


def planned(tmp_path, total, resumable=True, connections=8):
    dl = engine(tmp_path, connections=connections)
    dl.total, dl.resumable = total, resumable
    dl._plan()
    return dl


# ---------------------------------------------------------------- chunk maths

@pytest.mark.parametrize("chunk,expected", [
    (segmented.Chunk(0, 9, 10), True),
    (segmented.Chunk(0, 9, 9), False),
    (segmented.Chunk(0, 9, 11), True),
    (segmented.Chunk(0, -1, 0), False),      # unknown length: empty but unfinished
    (segmented.Chunk(0, -1, 5), False),
])
def test_chunk_complete(chunk, expected):
    assert chunk.complete is expected


def test_chunk_size_is_inclusive():
    assert segmented.Chunk(0, 9, 0).size == 10
    assert segmented.Chunk(10, 19, 0).size == 10


def test_plan_tiles_the_whole_file(tmp_path):
    total = 10 * MB
    dl = planned(tmp_path, total)

    assert len(dl.chunks) == 8
    assert dl.chunks[0].start == 0
    assert dl.chunks[-1].end == total - 1
    for a, b in zip(dl.chunks, dl.chunks[1:]):
        assert b.start == a.end + 1
    assert sum(c.size for c in dl.chunks) == total
    assert all(c.pos == 0 for c in dl.chunks)


def test_plan_gives_the_remainder_to_the_last_chunk(tmp_path):
    total = 10 * MB + 7
    dl = planned(tmp_path, total)
    span = total // 8
    assert [c.size for c in dl.chunks[:-1]] == [span] * 7
    assert dl.chunks[-1].size == span + 7
    assert sum(c.size for c in dl.chunks) == total


def test_plan_preallocates_and_journals(tmp_path):
    dl = planned(tmp_path, 10 * MB)
    assert (tmp_path / "f.bin").stat().st_size == 10 * MB
    saved = json.loads(dl.journal.read_text())
    assert saved["url_total"] == 10 * MB
    assert len(saved["chunks"]) == 8
    assert dl.journal.name == "f.bin.grab"


@pytest.mark.parametrize("total,resumable,connections,expected", [
    (2 * MB, True, 8, 1),          # not worth splitting
    (2 * MB + 1, True, 8, 8),
    (10 * MB, False, 8, 1),        # no ranges, no split
    (10 * MB, True, 1, 1),
    (10 * MB, True, 3, 3),
])
def test_plan_connection_count(tmp_path, total, resumable, connections, expected):
    dl = planned(tmp_path, total, resumable=resumable, connections=connections)
    assert len(dl.chunks) == expected
    assert dl.chunks[-1].end == total - 1


def test_plan_for_unknown_length_is_one_unfinished_chunk(tmp_path):
    dl = planned(tmp_path, 0)
    assert [(c.start, c.end, c.pos) for c in dl.chunks] == [(0, -1, 0)]
    assert not dl.chunks[0].complete          # the bug that downloaded nothing
    assert (tmp_path / "f.bin").stat().st_size == 0


def test_connections_floor_is_one(tmp_path):
    assert engine(tmp_path, connections=0).connections == 1


# ---------------------------------------------------------------- journal

def test_resume_reuses_saved_offsets(tmp_path):
    first = planned(tmp_path, 10 * MB)
    for i, c in enumerate(first.chunks):
        c.pos = 100 * i
    first._journal()

    second = engine(tmp_path)
    second.total, second.resumable = 10 * MB, True
    second._plan()
    assert [c.pos for c in second.chunks] == [100 * i for i in range(8)]
    assert [c.start for c in second.chunks] == [c.start for c in first.chunks]


def test_journal_is_ignored_when_the_size_changed(tmp_path):
    first = planned(tmp_path, 10 * MB)
    first.chunks[0].pos = 999
    first._journal()

    second = engine(tmp_path)
    second.total, second.resumable = 11 * MB, True
    second._plan()
    assert all(c.pos == 0 for c in second.chunks)
    assert second.chunks[-1].end == 11 * MB - 1


def test_journal_is_ignored_when_the_file_vanished(tmp_path):
    first = planned(tmp_path, 10 * MB)
    first.chunks[0].pos = 999
    first._journal()
    (tmp_path / "f.bin").unlink()

    second = engine(tmp_path)
    second.total, second.resumable = 10 * MB, True
    second._plan()
    assert all(c.pos == 0 for c in second.chunks)


def test_corrupt_journal_replans(tmp_path):
    dl = planned(tmp_path, 10 * MB)
    dl.journal.write_text("}{ not json")

    again = engine(tmp_path)
    again.total, again.resumable = 10 * MB, True
    again._plan()
    assert len(again.chunks) == 8
    assert json.loads(again.journal.read_text())["url_total"] == 10 * MB


# ---------------------------------------------------------------- probe

def test_probe_reads_size_and_range_support(tmp_path, serve):
    srv = serve.file()
    dl = engine(tmp_path, url=srv.url)
    meta = dl.probe()

    assert meta["total"] == len(PAYLOAD)
    assert meta["resumable"] is True
    assert meta["filename"] == "clip.mp4"
    assert meta["content_type"] == "video/mp4"
    assert srv.log == [("GET", "bytes=0-0")]      # one ranged GET settles both


def test_probe_falls_back_to_head_without_ranges(tmp_path, serve):
    srv = serve.file(accept_ranges=False)
    meta = engine(tmp_path, url=srv.url).probe()

    assert meta["total"] == len(PAYLOAD)
    assert meta["resumable"] is False
    assert ("HEAD", None) in srv.log


def test_probe_of_an_unknown_length_body(tmp_path, serve):
    srv = serve.file(accept_ranges=False, announce_length=False)
    meta = engine(tmp_path, url=srv.url).probe()
    assert meta["total"] == 0
    assert meta["resumable"] is False


@pytest.mark.parametrize("code,needle", [
    (403, "the server refused this link"),
    (401, "the server refused this link"),
    (404, "that URL is gone"),
    (500, "HTTP 500"),
])
def test_probe_rejects_non_2xx(tmp_path, serve, code, needle):
    """An error page has a Content-Length too; taking it as the size pinned the
    job at 0% forever with a few hundred bytes pre-allocated."""
    srv = serve.status(code)
    with pytest.raises(segmented.TransferError) as err:
        engine(tmp_path, url=srv.url).probe()

    assert f"HTTP {code}" in str(err.value)
    assert needle in str(err.value)
    assert not (tmp_path / "f.bin").exists()


@pytest.mark.parametrize("code,reason,needle", [
    (403, "Forbidden", "HTTP 403 Forbidden"),
    (401, None, "HTTP 401"),
    (404, "Not Found", "gone"),
    (429, "Too Many Requests", "HTTP 429 Too Many Requests"),
])
def test_status_text(code, reason, needle):
    assert needle in segmented.status_text(code, reason)


def test_probe_of_a_dead_socket_raises(tmp_path, serve):
    srv = serve.dropper()
    with pytest.raises(requests.RequestException):
        engine(tmp_path, url=srv.url).probe()


# ---------------------------------------------------------------- transfer

def test_multi_connection_download(tmp_path, serve):
    srv = serve.file(payload=BIG)
    dl = engine(tmp_path, url=srv.url, connections=8)
    dl.start()
    join_workers(dl)

    assert len(dl.chunks) == 8
    assert dl.complete
    assert dl.done_bytes == len(BIG)
    assert (tmp_path / "f.bin").read_bytes() == BIG
    assert wait_until(lambda: not dl.journal.exists(), timeout=5)
    # every chunk fetched its own range, not the whole file eight times
    ranges = {r for m, r in srv.log if m == "GET" and r and r != "bytes=0-0"}
    assert len(ranges) == 8


def test_resumed_download_asks_for_the_remaining_bytes(tmp_path, serve):
    srv = serve.file(payload=BIG)
    dest = tmp_path / "f.bin"

    first = engine(tmp_path, url=srv.url, connections=8)
    first.probe()
    first._plan()
    with open(dest, "r+b") as f:                  # pretend half of each chunk landed
        for c in first.chunks:
            c.pos = c.size // 2
            f.seek(c.start)
            f.write(BIG[c.start:c.start + c.pos])
    first._journal()
    halves = [c.pos for c in first.chunks]

    second = engine(tmp_path, url=srv.url, connections=8)
    second.probe()
    second._plan()
    assert [c.pos for c in second.chunks] == halves

    srv.log.clear()
    second.start()
    join_workers(second)

    assert second.complete
    assert dest.read_bytes() == BIG
    # each worker picked up exactly where the journal said it had stopped
    resumed = {f"bytes={c.start + h}-{c.end}"
               for c, h in zip(second.chunks, halves)}
    assert resumed <= {r for _, r in srv.log if r}


def test_download_without_range_support(tmp_path, serve):
    srv = serve.file(payload=BIG, accept_ranges=False)
    dl = engine(tmp_path, url=srv.url, connections=8)
    dl.start()
    join_workers(dl)

    assert len(dl.chunks) == 1
    assert dl.complete
    assert (tmp_path / "f.bin").read_bytes() == BIG
    worker_gets = [r for m, r in srv.log if m == "GET" and r != "bytes=0-0"]
    assert worker_gets == [None]                  # one plain stream, no Range


def test_download_with_no_content_length(tmp_path, serve):
    """total stays 0, so completion is 'the stream ended without failing'."""
    srv = serve.file(accept_ranges=False, announce_length=False)
    dl = engine(tmp_path, url=srv.url)
    dl.start()
    join_workers(dl)

    assert dl.total == 0
    assert dl.done_bytes == len(PAYLOAD)
    assert dl.complete
    assert not dl.failed
    assert (tmp_path / "f.bin").read_bytes() == PAYLOAD
    assert wait_until(lambda: not dl.journal.exists(), timeout=5)


def test_a_403_after_the_probe_fails_at_once(tmp_path, serve, no_backoff):
    srv = serve.flaky(code=403)
    dl = engine(tmp_path, url=srv.url)
    dl.start()
    join_workers(dl)

    assert dl.failed
    assert "HTTP 403" in dl.error
    assert "the server refused this link" in dl.error
    assert not dl.complete
    real = [r for _, r in srv.log if r != "bytes=0-0"]
    assert len(real) == 1                         # answered, not retried


def test_retries_are_bounded(tmp_path, serve, no_backoff):
    srv = serve.flaky(code=500)
    dl = engine(tmp_path, url=srv.url)
    dl.start()
    join_workers(dl)

    assert dl.failed
    assert f"Gave up after {segmented.MAX_RETRIES} retries" in dl.error
    real = [r for _, r in srv.log if r != "bytes=0-0"]
    assert len(real) == segmented.MAX_RETRIES + 1


@pytest.mark.parametrize("code", [408, 429])
def test_retryable_4xx_still_backs_off(tmp_path, serve, no_backoff, code):
    srv = serve.flaky(code=code)
    dl = engine(tmp_path, url=srv.url)
    dl.start()
    join_workers(dl)

    assert "Gave up after" in dl.error            # waited it out, then gave up
    real = [r for _, r in srv.log if r != "bytes=0-0"]
    assert len(real) == segmented.MAX_RETRIES + 1


def test_midstream_drop_without_a_length_is_fatal(tmp_path, serve, no_backoff):
    """No Range to resume from, so retrying would append a second partial copy."""
    srv = serve.truncating()
    dl = engine(tmp_path, url=srv.url)
    dl.start()
    join_workers(dl)

    assert dl.failed
    assert "cannot resume" in dl.error
    assert not dl.complete
    # probing an unknown length costs a ranged GET, a HEAD and an unranged GET;
    # the transfer after it is attempted exactly once
    assert [m for m, _ in srv.log] == ["GET", "HEAD", "GET", "GET"]


def test_failure_stops_the_sibling_workers(tmp_path, serve, no_backoff):
    srv = serve.flaky(code=403, payload=BIG)
    dl = engine(tmp_path, url=srv.url, connections=8)
    dl.start()
    join_workers(dl)

    assert len(dl.chunks) == 8
    assert dl.failed and dl._stop.is_set()
    assert all(not t.is_alive() for t in dl._threads)


def test_pause_leaves_the_journal_for_a_resume(tmp_path, serve):
    srv = serve.file(payload=BIG, slow=0.05)
    dl = engine(tmp_path, url=srv.url, connections=8)
    dl.start()
    dl.pause()
    join_workers(dl)

    assert dl.journal.exists()                    # resume reads this back
    assert (tmp_path / "f.bin").stat().st_size == len(BIG)   # still pre-allocated
    assert dl.done_bytes < len(BIG)
    assert not dl.complete


def test_cancel_removes_the_file_and_journal(tmp_path, serve):
    srv = serve.file(payload=BIG, slow=0.05)
    dl = engine(tmp_path, url=srv.url, connections=8)
    dl.start()
    wait_until(lambda: dl.done_bytes > 0, timeout=5)
    dl.cancel()
    join_workers(dl)

    assert not (tmp_path / "f.bin").exists()
    assert not dl.journal.exists()


def test_a_late_report_does_not_resurrect_a_cancelled_journal(tmp_path, serve):
    """_watch keeps reporting until the last worker notices the stop; that must
    not drop the journal back beside a file the user asked to throw away."""
    srv = serve.file(payload=BIG, slow=0.05)
    dl = engine(tmp_path, url=srv.url, connections=8)
    dl.start()
    wait_until(lambda: dl.done_bytes > 0, timeout=5)
    dl.cancel()
    dl._report()

    assert dl.discarded
    assert not dl.journal.exists()
    join_workers(dl)


def test_progress_updates_are_reported(tmp_path, serve):
    seen = []
    srv = serve.file(payload=BIG)
    dl = segmented.SegmentedDownload(srv.url, tmp_path / "f.bin", connections=4,
                                     on_update=seen.append)
    dl.start()
    join_workers(dl)
    wait_until(lambda: seen and seen[-1]["final"], timeout=5)

    last = seen[-1]
    assert last["done"] == len(BIG)
    assert last["total"] == len(BIG)
    assert last["final"] is True
    assert len(last["chunks"]) == 4
    assert sum(c["size"] for c in last["chunks"]) == len(BIG)


def test_filename_comes_from_the_url_tail(tmp_path, serve):
    srv = serve.file(name="deep/path/my%20clip.mp4")
    meta = engine(tmp_path, url=srv.url).probe()
    assert meta["filename"] == "my clip.mp4"      # percent-decoded


def test_filename_prefers_content_disposition():
    from types import SimpleNamespace
    resp = SimpleNamespace(
        headers={"content-disposition": 'attachment; filename="report v2.pdf"'},
        url="http://host/x/9f8a7b")
    assert segmented._filename_from(resp) == "report v2.pdf"


def test_filename_falls_back_when_the_url_has_no_tail():
    from types import SimpleNamespace
    resp = SimpleNamespace(headers={}, url="http://host/")
    assert segmented._filename_from(resp) == "download.bin"


# ------------------------------------------------- drops partway through a body

def test_a_ranged_drop_resumes_byte_exact(tmp_path, serve, no_backoff):
    """A CDN dying mid-body is only a hiccup when the server honours Range:
    the retry asks for the bytes it is missing and the file must match exactly."""
    srv = serve.interrupting(payload=BIG, accept_ranges=True,
                             cut_after=segmented.CHUNK_READ * 2, fail_times=2)
    dl = engine(tmp_path, url=srv.url, connections=2)
    dl.start()
    join_workers(dl)

    assert dl.complete
    assert (tmp_path / "f.bin").read_bytes() == BIG      # not one byte doubled


def test_a_drop_without_ranges_fails_instead_of_corrupting(tmp_path, serve, no_backoff):
    """Without Range the retry replays from byte zero while the file cursor is
    still mid-chunk, so the second copy lands on top of the first. Silent
    corruption is worse than a failed job — this has to stop."""
    srv = serve.interrupting(payload=BIG, accept_ranges=False,
                             cut_after=segmented.CHUNK_READ * 2, fail_times=1)
    dl = engine(tmp_path, url=srv.url)
    dl.start()
    join_workers(dl)

    assert dl.failed and not dl.complete
    assert "cannot resume" in dl.error
    landed = segmented.CHUNK_READ * 2
    written = (tmp_path / "f.bin").read_bytes()
    assert written[:landed] == BIG[:landed]              # what arrived is genuine
    assert written[landed:landed * 2] != BIG[:landed]    # no second copy behind it


def test_a_short_body_is_counted_not_spun_on(tmp_path, serve, no_backoff):
    """The body ends early without raising, so nothing in the except branch runs.
    That is the path that used to retry forever without counting an attempt."""
    srv = serve.short(payload=BIG, short_by=2048)
    dl = engine(tmp_path, url=srv.url, connections=1)
    dl.start()
    join_workers(dl)

    assert dl.failed
    assert "Gave up after" in dl.error
    gets = [c for c, _ in srv.log if c == "GET"]
    assert len(gets) <= segmented.MAX_RETRIES + 3        # bounded, not a hot loop


def test_a_valid_but_empty_response_cannot_spin_forever(tmp_path, serve, no_backoff):
    """A 206 with Content-Length: 0 is well formed, so nothing raises and the
    read loop simply ends with the chunk untouched. Only counting attempts in
    the exception handler leaves this retrying at full speed, forever."""
    srv = serve.empty(payload=BIG)
    dl = engine(tmp_path, url=srv.url, connections=1)
    dl.start()
    join_workers(dl, timeout=20)

    assert dl.failed
    assert "Gave up after" in dl.error
    gets = [c for c, _ in srv.log if c == "GET"]
    assert len(gets) <= segmented.MAX_RETRIES + 3


@pytest.mark.parametrize("raw,expect", [
    ("HTTPSConnectionPool(host='nosuch.example', port=443): Max retries exceeded "
     "(Caused by NameResolutionError(...nodename nor servname provided...))",
     "Could not find nosuch.example"),
    ("HTTPConnectionPool(host='127.0.0.1', port=9): NewConnectionError(...)",
     "127.0.0.1 refused the connection"),
    ("HTTPSConnectionPool(host='slow.example', port=443): Read timed out.",
     "slow.example stopped responding"),
])
def test_transport_errors_read_like_english(raw, expect):
    """A dead hostname used to reach the queue as a urllib3 repr."""
    assert segmented.transport_text(Exception(raw)).startswith(expect)

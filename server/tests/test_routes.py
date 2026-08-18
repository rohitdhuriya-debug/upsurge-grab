"""HTTP surface. The extension and the dashboard both depend on these shapes."""
import json

import pytest
from fastapi.testclient import TestClient

import config
import main
import segmented
from jobs import MANAGER


@pytest.fixture
def client():
    # every test here speaks for the local dashboard or the extension, so the
    # peer has to be loopback — that is what exempts them from the token
    with TestClient(main.app, client=("127.0.0.1", 51234)) as c:
        yield c


@pytest.fixture(autouse=True)
def _drop_jobs():
    yield
    for jid in list(MANAGER.order):
        MANAGER.remove(jid)


@pytest.fixture
def restore_config():
    before = dict(config.CFG)
    yield
    config.CFG.clear()
    config.CFG.update(before)
    config.save(config.CFG)


def no_tools(monkeypatch, found=None):
    """Pin ffmpeg/JS-runtime discovery so results do not depend on the machine."""
    found = found or {}
    monkeypatch.setattr(main.ytb.shutil, "which", lambda cmd, *a, **kw: found.get(cmd))


# ---------------------------------------------------------------- health

def test_health_without_the_extras(client, monkeypatch):
    no_tools(monkeypatch)
    body = client.get("/health").json()

    assert body["ok"] is True
    assert body["version"] == "1.0"
    assert body["download_dir"] == config.CFG["download_dir"]
    assert body["ffmpeg"] is False
    assert body["ffmpeg_path"] == ""
    assert body["js_runtime"] == ""


def test_health_reports_what_it_found(client, monkeypatch):
    no_tools(monkeypatch, {"ffmpeg": "/usr/bin/ffmpeg", "node": "/usr/bin/node"})
    body = client.get("/health").json()

    assert body["ffmpeg"] is True
    assert body["ffmpeg_path"] == "/usr/bin/ffmpeg"
    assert body["js_runtime"] == "node"


# ---------------------------------------------------------------- pairing

def test_pair_is_refused_off_loopback():
    auth = {"X-Grab-Token": config.CFG["token"]}
    with TestClient(main.app, client=("203.0.113.7", 40000)) as c:
        assert c.post("/pair", headers=auth).status_code == 405
        assert c.get("/pair", headers=auth).status_code == 403   # token is no key


def test_pair_hands_the_token_to_loopback(client):
    body = client.get("/pair").json()
    assert body["token"] == config.CFG["token"]
    assert body["download_dir"] == config.CFG["download_dir"]


# ---------------------------------------------------------------- config

def test_config_get_never_leaks_the_token(client):
    body = client.get("/config").json()
    assert "token" not in body
    assert body["connections"] == config.CFG["connections"]
    assert "js_runtimes" in body


def test_config_post_updates_and_persists(client, tmp_path, restore_config):
    dest = tmp_path / "new downloads"
    body = client.post("/config", json={
        "connections": 12,
        "speed_limit_kbps": 900,
        "js_runtimes": "node:/usr/local/bin/node",
        "download_dir": str(dest),
    }).json()

    assert body["connections"] == 12
    assert body["js_runtimes"] == "node:/usr/local/bin/node"
    assert "token" not in body
    assert dest.is_dir()                            # created on the way through

    on_disk = json.loads((config.CONFIG_PATH).read_text())
    assert on_disk["connections"] == 12
    assert on_disk["token"] == config.CFG["token"]  # still saved, just not returned


def test_config_post_leaves_untouched_keys_alone(client, restore_config):
    before = client.get("/config").json()
    after = client.post("/config", json={"connections": 4}).json()

    assert after["connections"] == 4
    assert after["download_dir"] == before["download_dir"]
    assert after["max_active_jobs"] == before["max_active_jobs"]


def test_config_post_rejects_a_bad_type(client):
    assert client.post("/config", json={"connections": "many"}).status_code == 422


# ---------------------------------------------------------------- jobs

def test_jobs_starts_empty(client):
    body = client.get("/jobs").json()
    assert body["jobs"] == []
    assert body["download_dir"] == config.CFG["download_dir"]


def test_download_then_list(client):
    snap = client.post("/download", json={
        "url": "http://127.0.0.1:1/clip.mp4", "title": "Clip"}).json()

    assert snap["kind"] == "direct"
    assert snap["filename"] == "clip.mp4"
    assert snap["title"] == "Clip"
    listed = client.get("/jobs").json()["jobs"]
    assert [j["id"] for j in listed] == [snap["id"]]


def test_download_infers_a_stream_for_a_page(client):
    snap = client.post("/download", json={
        "url": "https://www.youtube.com/watch?v=abc", "selector": "137+251"}).json()
    assert snap["kind"] == "stream"
    assert snap["filename"] is None
    assert snap["selector"] == "137+251"


def test_download_treats_a_known_site_as_a_stream_even_with_an_extension(client):
    snap = client.post("/download", json={
        "url": "https://www.youtube.com/watch?v=abc&f=movie.mp4"}).json()
    assert snap["kind"] == "stream"


def test_download_sanitises_the_filename(client):
    snap = client.post("/download", json={
        "url": "http://127.0.0.1:1/deep/my%20clip:v2<final>.mp4?token=abc"}).json()

    assert snap["filename"] == "my clip_v2_final_.mp4"
    assert snap["kind"] == "direct"


def test_download_filename_cannot_escape_the_download_dir(client):
    snap = client.post("/download", json={
        "url": "http://127.0.0.1:1/x/%2e%2e%2f%2e%2e%2fetc%2fpasswd.zip"}).json()

    name = snap["filename"]
    assert "/" not in name and "\\" not in name
    assert not name.startswith(".")


def test_download_sanitises_a_caller_supplied_filename(client):
    snap = client.post("/download", json={
        "url": "https://example.com/watch", "kind": "stream",
        "filename": "../../evil?name.mp4"}).json()
    assert snap["filename"] == "_.._evil_name.mp4"


def test_download_truncates_a_very_long_name(client):
    snap = client.post("/download", json={
        "url": "https://example.com/watch", "kind": "stream",
        "filename": "z" * 400 + ".mp4"}).json()
    assert len(snap["filename"]) == 180


def test_download_batch(client):
    out = client.post("/download/batch", json=[
        {"url": "http://127.0.0.1:1/one.mp4"},
        {"url": "http://127.0.0.1:1/two.mp4"},
    ]).json()

    assert [j["filename"] for j in out] == ["one.mp4", "two.mp4"]
    assert len(client.get("/jobs").json()["jobs"]) == 2


@pytest.mark.parametrize("action", ["pause", "resume", "cancel", "remove", "delete"])
def test_job_action_on_a_missing_job_is_404(client, action):
    r = client.post(f"/jobs/nosuchjob/{action}")
    assert r.status_code == 404
    assert r.json()["detail"] == "No such job"


def test_unknown_action_is_400(client):
    jid = client.post("/download",
                      json={"url": "http://127.0.0.1:1/clip.mp4"}).json()["id"]
    r = client.post(f"/jobs/{jid}/explode")
    assert r.status_code == 400


def test_pause_resume_cancel_through_the_api(client):
    jid = client.post("/download",
                      json={"url": "http://127.0.0.1:1/clip.mp4"}).json()["id"]

    assert client.post(f"/jobs/{jid}/pause").json() == {"ok": True}
    assert MANAGER.get(jid).status == "paused"

    client.post(f"/jobs/{jid}/resume")
    assert MANAGER.get(jid).status in ("queued", "running")

    client.post(f"/jobs/{jid}/cancel")
    assert MANAGER.get(jid).status == "canceled"

    client.post(f"/jobs/{jid}/remove")
    assert client.get("/jobs").json()["jobs"] == []


def test_clear_finished(client):
    keep = client.post("/download",
                       json={"url": "http://127.0.0.1:1/keep.mp4"}).json()["id"]
    gone = client.post("/download",
                       json={"url": "http://127.0.0.1:1/gone.mp4"}).json()["id"]
    MANAGER.get(gone).status = "done"
    MANAGER.get(keep).status = "paused"

    assert client.post("/jobs/clear-finished").json() == {"ok": True}
    assert [j["id"] for j in client.get("/jobs").json()["jobs"]] == [keep]


# ---------------------------------------------------------------- probe

@pytest.mark.parametrize("url", ["ftp://example.com/a.mp4", "example.com/a.mp4", ""])
def test_probe_needs_an_http_url(client, url):
    r = client.post("/probe", json={"url": url})
    assert r.status_code == 400
    assert "http" in r.json()["detail"]


def test_probe_of_a_direct_file(client, serve):
    srv = serve.file(name="holiday_1080p.mp4")
    body = client.post("/probe", json={"url": srv.url}).json()

    assert body["kind"] == "direct"
    assert body["title"] == "holiday_1080p.mp4"
    fmt = body["formats"][0]
    assert fmt["selector"] == "direct"
    assert fmt["label"] == "1080p"               # read out of the file name
    assert fmt["ext"] == "mp4"
    assert fmt["filesize"] == 40000
    assert fmt["resumable"] is True


def test_probe_of_a_direct_file_without_a_quality_hint(client, serve):
    srv = serve.file(name="clip.mp4")
    body = client.post("/probe", json={"url": srv.url}).json()
    assert body["formats"][0]["label"] == "Original file"


def test_probe_of_a_refused_file_is_502(client, serve):
    srv = serve.status(403)
    r = client.post("/probe", json={"url": srv.url})

    assert r.status_code == 502
    assert "HTTP 403" in r.json()["detail"]
    assert "the server refused this link" in r.json()["detail"]


def test_probe_drm_is_422(client, monkeypatch):
    def boom(url, cfg):
        raise RuntimeError("ERROR: This video is DRM protected")

    monkeypatch.setattr(main.ytb, "probe", boom)
    r = client.post("/probe", json={"url": "https://example.com/watch/1"})

    assert r.status_code == 422
    assert "DRM" in r.json()["detail"]


def test_probe_falls_back_to_the_direct_engine(client, serve, monkeypatch):
    """No extractor matched, but the URL was a plain file with no extension."""
    def boom(url, cfg):
        raise RuntimeError("ERROR: Unsupported URL: " + url)

    monkeypatch.setattr(main.ytb, "probe", boom)
    srv = serve.file(name="asset")
    body = client.post("/probe", json={"url": srv.url}).json()

    assert body["kind"] == "direct"
    assert body["title"] == "asset"
    assert body["formats"][0]["filesize"] == 40000


def test_probe_unsupported_url_without_a_file_behind_it_is_502(client, serve,
                                                              monkeypatch):
    def boom(url, cfg):
        raise RuntimeError("ERROR: Unsupported URL: " + url)

    monkeypatch.setattr(main.ytb, "probe", boom)
    srv = serve.status(404, name="asset")
    r = client.post("/probe", json={"url": srv.url})

    assert r.status_code == 502
    assert r.json()["detail"] == (
        "No extractor matches that site. If it's a direct file link, it will "
        "still download.")


def test_probe_error_is_translated(client, monkeypatch):
    no_tools(monkeypatch)                        # nothing to run JS in

    def boom(url, cfg):
        raise RuntimeError("ERROR: unable to download video data: "
                           "HTTP Error 403: Forbidden")

    monkeypatch.setattr(main.ytb, "probe", boom)
    r = client.post("/probe", json={"url": "https://example.com/watch/1"})

    assert r.status_code == 502
    assert "no JavaScript runtime is installed" in r.json()["detail"]


def test_probe_login_error_is_translated(client, monkeypatch):
    def boom(url, cfg):
        raise RuntimeError("ERROR: Private video. Sign in if you've been granted access")

    monkeypatch.setattr(main.ytb, "probe", boom)
    r = client.post("/probe", json={"url": "https://example.com/watch/1"})

    assert r.status_code == 502
    assert "cookies_from_browser" in r.json()["detail"]


def test_probe_of_a_playlist_is_passed_through(client, monkeypatch):
    monkeypatch.setattr(main.ytb, "probe",
                        lambda url, cfg: {"kind": "playlist", "count": 2,
                                          "title": "Mix", "items": []})
    body = client.post("/probe", json={"url": "https://example.com/list/1"}).json()
    assert body["kind"] == "playlist" and body["count"] == 2


# ---------------------------------------------------------------- helpers

@pytest.mark.parametrize("raw,clean", [
    ("clip.mp4", "clip.mp4"),
    ("a/b\\c.mp4", "a_b_c.mp4"),
    ('why?"this":<is>|bad*.mp4', "why__this___is__bad_.mp4"),
    ("  spaced .mp4  ", "spaced .mp4"),
    ("...", None),
    ("", None),
    (None, None),
])
def test_safe_name(raw, clean):
    assert main._safe_name(raw) == clean


def test_safe_name_strips_control_characters():
    assert main._safe_name("clip\x00\x1f.mp4") == "clip__.mp4"


@pytest.mark.parametrize("url,known", [
    ("https://youtu.be/abc", True),
    ("https://www.instagram.com/p/1", True),
    ("https://x.com/i/status/1", True),
    ("https://cdn.example.com/a.mp4", False),
])
def test_known_site(url, known):
    assert main._is_known_site(url) is known


# ---------------------------------------------------------------- reveal

def opened(monkeypatch):
    """Catch the file-browser launch instead of popping a real window open."""
    calls = []
    monkeypatch.setattr(main.subprocess, "Popen", lambda argv, *a, **kw: calls.append(argv))
    return calls


def test_reveal_opens_the_containing_folder(client, monkeypatch, tmp_path):
    calls = opened(monkeypatch)
    monkeypatch.setattr(main.sys, "platform", "darwin")
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"x")

    assert client.post("/reveal", json={"path": str(clip)}).json() == {"ok": True}
    assert calls == [["open", str(tmp_path)]]      # the folder, not the file


def test_reveal_of_a_directory_opens_it_directly(client, monkeypatch, tmp_path):
    calls = opened(monkeypatch)
    monkeypatch.setattr(main.sys, "platform", "linux")

    client.post("/reveal", json={"path": str(tmp_path)})
    assert calls == [["xdg-open", str(tmp_path)]]


def test_reveal_defaults_to_the_download_dir(client, monkeypatch):
    calls = opened(monkeypatch)
    monkeypatch.setattr(main.sys, "platform", "darwin")

    client.post("/reveal", json={})
    assert calls == [["open", config.CFG["download_dir"]]]


def test_reveal_reports_a_failure(client, monkeypatch, tmp_path):
    def boom(*a, **kw):
        raise OSError("no file browser here")

    monkeypatch.setattr(main.subprocess, "Popen", boom)
    monkeypatch.setattr(main.sys, "platform", "linux")
    r = client.post("/reveal", json={"path": str(tmp_path)})

    assert r.status_code == 500
    assert "no file browser here" in r.json()["detail"]


def test_index_serves_the_dashboard(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "<html" in r.text.lower()


def test_transfer_error_reaches_the_client_as_text(client, serve, monkeypatch):
    """A raised TransferError must not turn into an empty 500."""
    srv = serve.status(500)
    r = client.post("/probe", json={"url": srv.url})
    assert r.status_code == 502
    assert isinstance(r.json()["detail"], str)
    assert issubclass(segmented.TransferError, Exception)


def test_download_rejects_a_non_http_scheme(client):
    r = client.post("/download", json={"url": "file:///etc/passwd.zip"})
    assert r.status_code == 400
    assert "http" in r.json()["detail"].lower()


def test_every_action_on_an_unknown_job_is_a_404(client):
    # "clear" used to slip past the guard and answer 400 instead
    for action in ("pause", "resume", "cancel", "remove", "delete", "clear"):
        assert client.post(f"/jobs/nope/{action}").status_code == 404, action

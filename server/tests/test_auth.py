"""Token enforcement. This is what stands between a tunnel URL and the user's Mac,
so every way in gets its own case: the three carriers, the three modes, and the
routes that stay loopback-only no matter how good the caller's token is.
"""
import json
import time
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

import config
import main
from jobs import MANAGER

TOKEN = config.CFG["token"]
BAD = "not-the-token-at-all"


@pytest.fixture(autouse=True)
def _no_delay(monkeypatch):
    """The rejection toll is real; paying it in every test is not worth 20 seconds."""
    monkeypatch.setattr(main, "AUTH_FAIL_DELAY", 0)


@pytest.fixture(autouse=True)
def _restore_mode():
    before = {k: config.CFG.get(k) for k in ("require_token", "host", "token")}
    yield
    config.CFG.update(before)


@pytest.fixture
def local():
    with TestClient(main.app, client=("127.0.0.1", 51234)) as c:
        yield c


@pytest.fixture
def remote():
    with TestClient(main.app, client=("203.0.113.7", 40000)) as c:
        yield c


def opened(monkeypatch):
    calls = []
    monkeypatch.setattr(main.subprocess, "Popen", lambda argv, *a, **kw: calls.append(argv))
    return calls


# ---------------------------------------------------------------- auto mode

def test_loopback_needs_nothing_in_auto(local):
    assert config.CFG["require_token"] == "auto"
    assert local.get("/jobs").status_code == 200
    assert local.get("/config").status_code == 200
    assert local.post("/probe", json={"url": "nope"}).status_code == 400  # reached it


def test_off_loopback_is_401_in_auto(remote):
    r = remote.get("/jobs")
    assert r.status_code == 401
    assert r.json() == {"detail": "Token required", "auth": "token"}
    assert r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("carrier", ["bearer", "header", "query"])
def test_every_carrier_opens_the_door(remote, carrier):
    kw = {"bearer": {"headers": {"Authorization": f"Bearer {TOKEN}"}},
          "header": {"headers": {"X-Grab-Token": TOKEN}},
          "query": {"params": {"token": TOKEN}}}[carrier]
    r = remote.get("/jobs", **kw)
    assert r.status_code == 200
    assert r.json()["download_dir"] == config.CFG["download_dir"]


@pytest.mark.parametrize("headers", [
    {"Authorization": f"Bearer {BAD}"},
    {"Authorization": f"Basic {TOKEN}"},          # right secret, wrong scheme
    {"X-Grab-Token": BAD},
    {"X-Grab-Token": TOKEN[:-1]},                 # a near miss is still a miss
    {"X-Grab-Token": TOKEN + "x"},
    {"X-Grab-Token": TOKEN.upper()},
    {"X-Grab-Token": ""},
    {},
])
def test_a_wrong_token_stays_out(remote, headers):
    assert remote.get("/jobs", headers=headers).status_code == 401


def test_a_present_authorization_header_is_not_second_guessed(remote):
    """Bearer comes first, so a bad one loses even when the query has a good one."""
    r = remote.get("/jobs", headers={"Authorization": f"Bearer {BAD}"},
                   params={"token": TOKEN})
    assert r.status_code == 401


def test_x_grab_token_beats_the_query_string(remote):
    assert remote.get("/jobs", headers={"X-Grab-Token": TOKEN},
                      params={"token": BAD}).status_code == 200


# ---------------------------------------------------------------- the modes

def test_require_token_true_asks_even_on_loopback(local):
    config.CFG["require_token"] = True
    assert local.get("/jobs").status_code == 401
    assert local.get("/jobs", headers={"X-Grab-Token": TOKEN}).status_code == 200


def test_require_token_false_lets_anyone_in(remote):
    config.CFG["require_token"] = False
    assert remote.get("/jobs").status_code == 200


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", ""])
def test_a_wide_bind_forces_the_token_on(local, host):
    config.CFG["host"] = host
    config.CFG["require_token"] = False          # explicitly off, and overruled
    assert config.auth_mode(config.CFG) is True
    assert local.get("/jobs").status_code == 401


@pytest.mark.parametrize("value,mode", [
    ("auto", "auto"), ("", "auto"), ("banana", "auto"), (None, "auto"),
    (True, True), ("true", True), ("YES", True), ("1", True),
    (False, False), ("false", False), ("off", False), ("0", False),
])
def test_require_token_is_read_forgivingly(value, mode):
    assert config.auth_mode({"host": "127.0.0.1", "require_token": value}) == mode


# ---------------------------------------------------------------- proxied peers

def test_a_relayed_request_loses_the_loopback_exemption(local):
    """cloudflared connects from 127.0.0.1, so the peer looks local. The header
    it adds cannot buy trust, but it does take the free pass away."""
    assert local.get("/jobs", headers={"X-Forwarded-For": "203.0.113.9"}
                     ).status_code == 401
    assert local.get("/jobs", headers={"X-Forwarded-For": "127.0.0.1"}
                     ).status_code == 401       # claiming loopback earns nothing
    assert local.get("/jobs", headers={"CF-Connecting-IP": "203.0.113.9"}
                     ).status_code == 401


def test_a_relayed_request_still_works_with_the_token(local):
    assert local.get("/jobs", headers={"X-Forwarded-For": "203.0.113.9",
                                       "X-Grab-Token": TOKEN}).status_code == 200


# ---------------------------------------------------------------- loopback only

def test_reveal_is_refused_off_loopback_even_with_a_token(remote, monkeypatch, tmp_path):
    calls = opened(monkeypatch)
    r = remote.post("/reveal", json={"path": str(tmp_path)},
                    headers={"X-Grab-Token": TOKEN})
    assert r.status_code == 403
    assert r.json()["detail"] == "Loopback only"
    assert calls == []                           # nothing opened on the desktop


def test_reveal_is_refused_through_a_same_host_tunnel(local, monkeypatch, tmp_path):
    calls = opened(monkeypatch)
    r = local.post("/reveal", json={"path": str(tmp_path)},
                   headers={"X-Grab-Token": TOKEN, "CF-Ray": "abc-SJC"})
    assert r.status_code == 403
    assert calls == []


def test_pair_is_refused_off_loopback_even_with_a_token(remote):
    r = remote.get("/pair", headers={"X-Grab-Token": TOKEN})
    assert r.status_code == 403
    assert "token" not in r.json()


def test_pair_still_works_locally(local):
    assert local.get("/pair").json()["token"] == TOKEN


# ---------------------------------------------------------------- health

def test_health_tells_a_stranger_nothing_but_that_it_is_alive(remote):
    body = remote.get("/health").json()
    assert body == {"ok": True, "version": "1.0", "auth": "token"}
    assert "download_dir" not in body and "ffmpeg_path" not in body


def test_health_is_whole_again_with_a_token(remote):
    body = remote.get("/health", headers={"X-Grab-Token": TOKEN}).json()
    assert body["download_dir"] == config.CFG["download_dir"]
    assert "js_runtime" in body
    assert body["local"] is False           # so the page can hide /reveal


def test_health_marks_a_local_caller_local(local):
    assert local.get("/health").json()["local"] is True
    assert local.get("/health", headers={"Via": "1.1 tunnel"}
                     ).json().get("local") is None      # relayed: not even asked


def test_health_stays_bare_when_the_token_is_wrong(remote):
    body = remote.get("/health", headers={"X-Grab-Token": BAD}).json()
    assert "download_dir" not in body


def test_health_is_whole_on_loopback(local):
    assert "download_dir" in local.get("/health").json()


# ---------------------------------------------------------------- the shell

def test_the_dashboard_shell_loads_without_a_token(remote):
    """It has to render before it can ask for one; the page itself holds no data."""
    r = remote.get("/")
    assert r.status_code == 200
    assert "<html" in r.text.lower()
    assert config.CFG["token"] not in r.text


def test_static_ui_assets_are_public(remote):
    assert remote.get("/ui/index.html").status_code == 200


def test_preflight_is_not_challenged(remote):
    r = remote.options("/download", headers={
        "Origin": "chrome-extension://abcdef",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-grab-token",
    })
    assert r.status_code == 200


def test_a_refusal_still_carries_cors_headers(remote):
    """Without these the extension sees a network error instead of a 401."""
    r = remote.get("/jobs", headers={"Origin": "chrome-extension://abcdef"})
    assert r.status_code == 401
    assert r.headers["access-control-allow-origin"] == "chrome-extension://abcdef"


# ---------------------------------------------------------------- coverage

@pytest.mark.parametrize("method,path,body", [
    ("get", "/jobs", None),
    ("get", "/config", None),
    ("post", "/config", {"connections": 4}),
    ("post", "/probe", {"url": "https://example.com/x"}),
    ("post", "/download", {"url": "https://example.com/x.mp4"}),
    ("post", "/download/batch", [{"url": "https://example.com/x.mp4"}]),
    ("post", "/jobs/abc/pause", None),
    ("post", "/jobs/clear-finished", None),
    ("post", "/reveal", {}),
    ("get", "/pair", None),
    ("post", "/jobs/abc/resume", None),
    ("post", "/jobs/abc/cancel", None),
    ("post", "/jobs/abc/remove", None),
    ("post", "/jobs/abc/delete", None),
    ("get", "/openapi.json", None),
    ("get", "/docs", None),
    ("get", "/redoc", None),
    ("get", "/nothing-here", None),
])
def test_no_route_answers_a_stranger(remote, method, path, body):
    r = getattr(remote, method)(path, **({"json": body} if body is not None else {}))
    assert r.status_code == 401, path
    # one shape for every door, so a probe cannot tell which ones exist
    assert r.json() == {"detail": "Token required", "auth": "token"}, path
    assert r.headers["www-authenticate"] == "Bearer", path


@pytest.mark.parametrize("method,path,body", [
    ("get", "/jobs", None),
    ("post", "/config", {"connections": 4}),
    ("get", "/pair", None),
    ("get", "/nothing-here", None),
])
def test_a_wrong_token_is_told_exactly_what_no_token_is_told(remote, method, path, body):
    """Same body, same header, same 401 — replying differently to a near miss
    would confirm the guess was the right shape."""
    kw = {"json": body} if body is not None else {}
    blank = getattr(remote, method)(path, **kw)
    wrong = getattr(remote, method)(path, headers={"X-Grab-Token": BAD}, **kw)

    assert blank.status_code == wrong.status_code == 401, path
    assert blank.json() == wrong.json(), path
    assert blank.headers["www-authenticate"] == wrong.headers["www-authenticate"]


def test_a_stranger_cannot_read_the_token_from_config(remote):
    body = remote.get("/config", headers={"X-Grab-Token": TOKEN}).json()
    assert "token" not in body


def test_rejection_is_not_free(remote, monkeypatch):
    monkeypatch.setattr(main, "AUTH_FAIL_DELAY", 0.2)
    start = time.monotonic()
    assert remote.get("/jobs").status_code == 401
    assert time.monotonic() - start >= 0.2


# ---------------------------------------------------------------- peer parsing

@pytest.mark.parametrize("host,local", [
    ("127.0.0.1", True), ("127.0.0.53", True), ("::1", True), ("[::1]", True),
    ("localhost", True), ("::ffff:127.0.0.1", True), ("fe80::1%en0", False),
    ("0.0.0.0", False), ("192.168.1.5", False), ("203.0.113.7", False),
    ("evil.example.com", False), ("", False), (None, False),
])
def test_is_loopback(host, local):
    assert config.is_loopback(host) is local


def test_token_ok_rejects_the_blanks():
    cfg = {"token": TOKEN}
    assert config.token_ok(cfg, TOKEN) is True
    assert config.token_ok(cfg, None) is False
    assert config.token_ok(cfg, "") is False
    assert config.token_ok(cfg, "ünicode") is False      # must not raise
    assert config.token_ok({"token": ""}, "") is False   # no empty-key backdoor
    assert config.token_ok({}, "anything") is False


# ---------------------------------------------------------------- carrier order

def test_an_empty_bearer_lets_the_next_carrier_speak(remote):
    """A scheme with nothing after it is a client that had no token, not a
    carrier that answered — the header behind it still gets its turn."""
    for auth in ("Bearer", "Bearer ", "Bearer    ", "Basic abc", "Token xyz"):
        assert remote.get("/jobs", headers={"Authorization": auth,
                                            "X-Grab-Token": TOKEN}
                          ).status_code == 200, auth


def test_a_blank_header_falls_through_to_the_query(remote):
    assert remote.get("/jobs", headers={"X-Grab-Token": "   "},
                      params={"token": TOKEN}).status_code == 200


def test_the_carriers_are_trimmed(remote):
    assert remote.get("/jobs", headers={"X-Grab-Token": f"  {TOKEN}  "}
                      ).status_code == 200
    assert remote.get("/jobs", headers={"Authorization": f"Bearer  {TOKEN} "}
                      ).status_code == 200
    assert remote.get("/jobs", params={"token": f" {TOKEN} "}).status_code == 200


def test_the_query_carrier_is_good_on_any_route(remote):
    """The tunnel link only ever opens the dashboard, but the rule is per
    request, not per route — a client that only has the query form still works."""
    assert remote.post("/probe", params={"token": TOKEN},
                       json={"url": "nope"}).status_code == 400   # past the gate
    assert remote.post("/jobs/clear-finished", params={"token": TOKEN}
                       ).status_code == 200
    assert remote.get("/health", params={"token": TOKEN}).json()["download_dir"]


def test_an_empty_query_token_is_not_a_token(remote):
    assert remote.get("/jobs", params={"token": ""}).status_code == 401
    assert remote.get("/jobs", params={"token": "   "}).status_code == 401


# ---------------------------------------------------------------- the compare

def test_the_token_is_compared_in_constant_time():
    """== stops at the first wrong byte, which leaks the secret one character at
    a time to anyone timing the replies. compare_digest does not stop early."""
    seen = []
    real = config.secrets.compare_digest
    try:
        config.secrets.compare_digest = lambda a, b: seen.append((a, b)) or real(a, b)
        assert config.token_ok({"token": TOKEN}, TOKEN) is True
    finally:
        config.secrets.compare_digest = real
    assert seen == [(TOKEN.encode(), TOKEN.encode())]   # whole value, both sides


def test_nothing_but_the_compare_decides(remote):
    """If a plain == sat anywhere in the path, forcing the compare to say yes
    would not be enough to get in. It is, so nothing else is judging the bytes."""
    real = config.secrets.compare_digest
    try:
        config.secrets.compare_digest = lambda a, b: True
        assert remote.get("/jobs", headers={"X-Grab-Token": BAD}).status_code == 200
    finally:
        config.secrets.compare_digest = real


# ---------------------------------------------------------------- nothing moves

@pytest.fixture
def restore_config():
    before = dict(config.CFG)
    yield
    config.CFG.clear()
    config.CFG.update(before)
    config.save(config.CFG)


@pytest.fixture
def drop_jobs():
    yield
    for jid in list(MANAGER.order):
        MANAGER.remove(jid)


@pytest.mark.parametrize("headers", [
    {}, {"X-Grab-Token": BAD}, {"Authorization": f"Bearer {BAD}"},
])
def test_a_stranger_cannot_change_the_config(remote, headers):
    before = dict(config.CFG)
    on_disk = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))

    r = remote.post("/config", headers=headers, json={
        "connections": 99, "speed_limit_kbps": 1, "download_dir": "/tmp/elsewhere"})

    assert r.status_code == 401
    assert config.CFG == before                  # not in memory
    assert json.loads(config.CONFIG_PATH.read_text(encoding="utf-8")) == on_disk


def test_the_lock_itself_is_not_settable_over_the_api(local, restore_config):
    """Holding the token is not the same as being allowed to unlock the door for
    everyone: require_token, host and the token are config.json edits only."""
    r = local.post("/config", json={"connections": 5, "require_token": False,
                                    "token": "picked-by-the-caller", "host": "0.0.0.0"})

    assert r.status_code == 200
    assert config.CFG["require_token"] == "auto"
    assert config.CFG["token"] == TOKEN
    assert config.CFG["host"] == "127.0.0.1"
    assert config.CFG["connections"] == 5        # the real field did land
    assert "token" not in r.json()


def test_a_refused_call_never_reaches_the_job_manager(local, remote, drop_jobs):
    snap = local.post("/download", json={"url": "http://127.0.0.1:1/clip.mp4"}).json()

    assert remote.post("/download", json={"url": "http://127.0.0.1:1/other.mp4"}
                       ).status_code == 401
    assert remote.post(f"/jobs/{snap['id']}/cancel").status_code == 401
    assert remote.post(f"/jobs/{snap['id']}/delete").status_code == 401
    assert remote.post("/jobs/clear-finished").status_code == 401

    listed = local.get("/jobs").json()["jobs"]
    assert [j["id"] for j in listed] == [snap["id"]]   # none added, none killed
    assert listed[0]["status"] != "cancelled"


# ---------------------------------------------------------------- forged peers

@pytest.mark.parametrize("header", config.FORWARDED_HEADERS)
def test_every_forwarded_header_withdraws_the_exemption(local, header):
    assert local.get("/jobs", headers={header: "203.0.113.9"}).status_code == 401
    assert local.get("/jobs", headers={header: "203.0.113.9",
                                       "X-Grab-Token": TOKEN}).status_code == 200


@pytest.mark.parametrize("header", ["X-Forwarded-For", "X-Real-IP",
                                    "CF-Connecting-IP", "Via", "Forwarded"])
def test_a_forwarded_header_cannot_buy_loopback(remote, monkeypatch, tmp_path, header):
    """The direction that would be a real hole: a stranger writing
    X-Forwarded-For: 127.0.0.1 to talk his way onto the desktop routes."""
    calls = opened(monkeypatch)
    h = {header: "127.0.0.1", "X-Grab-Token": TOKEN}

    assert remote.post("/reveal", json={"path": str(tmp_path)},
                       headers=h).status_code == 403
    assert remote.get("/pair", headers=h).status_code == 403
    assert remote.get("/health", headers=h).json()["local"] is False
    assert calls == []


def test_the_gate_reads_the_socket_peer_not_a_header(local, remote):
    """require_token: true takes loopback out of it entirely, so the only thing
    a header could ever move is the loopback-only verdict — and it cannot."""
    config.CFG["require_token"] = True
    assert local.get("/jobs").status_code == 401
    assert remote.get("/jobs", headers={"X-Forwarded-For": "127.0.0.1"}
                      ).status_code == 401


# ---------------------------------------------------------------- mode true

def test_pair_asks_for_the_token_too_when_the_mode_is_true(local):
    config.CFG["require_token"] = True
    assert local.get("/pair").status_code == 401
    assert local.get("/pair", headers={"X-Grab-Token": TOKEN}).json()["token"] == TOKEN


def test_a_remote_401_comes_before_the_403(remote):
    """Both refusals apply to /pair; the gate is outside the route, so it answers
    first and a stranger never learns the route is loopback-only."""
    config.CFG["require_token"] = True
    assert remote.get("/pair").status_code == 401
    assert remote.get("/pair", headers={"X-Grab-Token": TOKEN}).status_code == 403


def test_reveal_is_still_shut_when_auth_is_off(remote, monkeypatch, tmp_path):
    """require_token: false is "I trust this network", not "open my Finder"."""
    config.CFG["require_token"] = False
    calls = opened(monkeypatch)

    assert remote.post("/reveal", json={"path": str(tmp_path)}).status_code == 403
    assert remote.get("/pair").status_code == 403
    assert calls == []


def test_health_still_marks_a_token_bearing_local_caller_local(local):
    config.CFG["require_token"] = True
    body = local.get("/health", headers={"X-Grab-Token": TOKEN}).json()
    assert body["local"] is True and body["download_dir"]


def test_the_shell_stays_public_in_the_strictest_mode(remote):
    """The page has to render before it can ask for a token, so it is the one
    thing a stranger may always have — and it carries nothing."""
    config.CFG["require_token"] = True
    assert remote.get("/").status_code == 200
    assert remote.get("/ui/index.html").status_code == 200
    assert remote.get("/health").json() == {"ok": True, "version": "1.0",
                                            "auth": "token"}


def test_an_empty_token_locks_the_door_rather_than_removing_it(local, remote):
    """A config edited down to "token": "" must not become a skeleton key."""
    config.CFG["token"] = ""
    config.CFG["require_token"] = True
    for headers in ({}, {"X-Grab-Token": ""}, {"X-Grab-Token": "anything"},
                    {"Authorization": "Bearer "}, {"Authorization": "Bearer x"}):
        assert remote.get("/jobs", headers=headers).status_code == 401
        assert local.get("/jobs", headers=headers).status_code == 401


# ---------------------------------------------------------------- leak check

def test_the_anonymous_health_body_carries_nothing_from_the_config(remote):
    body = remote.get("/health").json()
    text = json.dumps(body)

    for key in ("download_dir", "ffmpeg", "ffmpeg_path", "js_runtime",
                "host", "port", "token", "local"):
        assert key not in body
    assert config.CFG["download_dir"] not in text
    assert TOKEN not in text


@pytest.mark.parametrize("path", [
    "/ui/%2e%2e/jobs", "/ui%2f../jobs", "/health/", "/jobs/", "/Jobs",
    "/jobs%00", "/./jobs",
])
def test_no_dressed_up_path_walks_past_the_gate(remote, path):
    """The public list is matched exactly and /ui/ only ever reaches static
    files, so a path that is not literally a route cannot borrow their pass."""
    r = remote.get(path)
    assert r.status_code in (401, 404), path
    assert "download_dir" not in r.text, path


@pytest.mark.parametrize("path", ["/uixyz", "/ui-old/index.html", "/healthz",
                                  "/health.json", "/favicon.ico.map"])
def test_a_path_that_merely_starts_like_a_public_one_is_not_public(remote, path):
    """The free pass belongs to /ui/ and to the listed paths themselves, never
    to everything that happens to begin with the same letters."""
    r = remote.get(path)
    assert r.status_code == 401, path
    assert r.json()["auth"] == "token", path


def test_a_web_page_origin_is_not_allowed_to_read_a_reply(remote):
    """Through a tunnel the daemon sits on the open web, where any page can send
    it a request; the browser must refuse to hand that page the answer."""
    r = remote.get("/health", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers

    pre = remote.options("/download", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in pre.headers


def test_a_good_call_pays_no_toll(remote, monkeypatch):
    """The delay exists to make guessing expensive, not to slow the dashboard."""
    monkeypatch.setattr(main, "AUTH_FAIL_DELAY", 0.5)
    start = time.monotonic()

    assert remote.get("/jobs", headers={"X-Grab-Token": TOKEN}).status_code == 200
    assert time.monotonic() - start < 0.25


# ---------------------------------------------------------------- startup

@pytest.fixture
def served(monkeypatch):
    """Walk the startup path without binding a socket."""
    seen = {}
    monkeypatch.setattr(main.uvicorn, "run",
                        lambda app, **kw: seen.update(kw, app=app))
    return seen


def test_uvicorn_is_told_not_to_trust_a_proxy(served):
    """With proxy_headers on, uvicorn would rewrite client.host from
    X-Forwarded-For — and cloudflared connects from 127.0.0.1, so a stranger
    could claim loopback and walk into /reveal."""
    main.run()
    assert served["proxy_headers"] is False
    assert served["host"] == config.CFG["host"]
    assert served["port"] == config.CFG["port"]


def test_the_banner_hands_over_the_token_and_a_link(served, capsys):
    main.run()
    out = capsys.readouterr().out
    assert TOKEN in out
    assert f"/?token={quote(TOKEN, safe='')}" in out


def test_the_banner_keeps_the_token_to_itself_when_auth_is_off(served, capsys):
    config.CFG["require_token"] = False
    main.run()
    assert TOKEN not in capsys.readouterr().out


def test_a_wide_bind_without_a_token_refuses_to_start(served):
    """Binding to 0.0.0.0 with nothing to check would publish the whole API to
    the LAN, so the daemon would rather not come up at all."""
    config.CFG["host"] = "0.0.0.0"
    config.CFG["token"] = "   "
    with pytest.raises(SystemExit):
        main.run()
    assert served == {}


# ---------------------------------------------------------- config is not a shell

AUTH = {"X-Grab-Token": TOKEN}


@pytest.mark.parametrize("key,value", [
    ("ffmpeg_location", "/tmp/evil"),
    ("js_runtimes", "deno:/tmp/evil"),
    ("download_dir", "/tmp/anywhere"),
])
def test_a_remote_token_holder_cannot_repoint_the_binaries(remote, key, value):
    """yt-dlp executes ffmpeg_location and js_runtimes as binaries. If a stolen
    token could set them, a tunnel would hand out command execution rather than
    downloads, so these stay changeable only from the machine itself."""
    r = remote.post("/config", json={key: value}, headers=AUTH)
    assert r.status_code == 403
    assert key in r.json()["detail"]


def test_the_same_change_is_allowed_from_this_machine(local, tmp_path):
    r = local.post("/config", json={"download_dir": str(tmp_path / "dl")})
    assert r.status_code == 200


def test_harmless_settings_still_travel(remote):
    assert remote.post("/config", json={"connections": 4},
                       headers=AUTH).status_code == 200


# ---------------------------------------------------- the extension's bootstrap

def test_pair_answers_the_extension_even_when_the_token_is_required(local):
    """/pair is where the extension learns the token. Demanding that token
    first is a deadlock, and its real guard was always locality."""
    config.CFG["require_token"] = True
    r = local.get("/pair", headers={"Host": "127.0.0.1:8899"})
    assert r.status_code == 200
    assert r.json()["token"] == TOKEN


@pytest.mark.parametrize("host", ["evil.com", "attacker.example:8899", "grab.evil.com"])
def test_a_rebound_page_cannot_read_the_token_off_pair(local, host):
    """DNS rebinding hands an attacker's page a loopback peer, so the peer alone
    cannot be trusted. The Host header it cannot forge is what gives it away."""
    config.CFG["require_token"] = True
    assert local.get("/pair", headers={"Host": host}).status_code == 401


def test_pair_still_refuses_a_remote_caller_holding_the_token(remote):
    config.CFG["require_token"] = True
    r = remote.get("/pair", headers={"X-Grab-Token": TOKEN, "Host": "127.0.0.1:8899"})
    assert r.status_code == 403

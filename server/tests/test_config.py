"""config.py builds its paths at import time, so every case loads a private copy
of the module rather than reloading the shared one and leaking state sideways."""
import importlib.util
import json
import re
from pathlib import Path
from urllib.parse import quote

import pytest

from conftest import SERVER_DIR

_counter = iter(range(1000))


def load_config(monkeypatch, home: Path, fake_user_home: Path | None = None):
    monkeypatch.setenv("GRAB_HOME", str(home))
    # DEFAULTS bakes in ~/Downloads at import time; keep that out of the real home
    target = fake_user_home or home
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: target))
    name = f"config_under_test_{next(_counter)}"
    spec = importlib.util.spec_from_file_location(name, SERVER_DIR / "config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_first_load_writes_a_token_and_makes_the_dirs(tmp_path, monkeypatch):
    home = tmp_path / "grabhome"
    cfg = load_config(monkeypatch, home)

    assert home.is_dir()
    assert (home / "config.json").exists()
    assert len(cfg.CFG["token"]) >= 24
    # it travels in a header and in a ?token= link, so it has to survive both
    # untouched — a token that needs escaping would arrive as something else
    assert re.fullmatch(r"[A-Za-z0-9_-]+", cfg.CFG["token"])
    assert quote(cfg.CFG["token"], safe="") == cfg.CFG["token"]
    assert Path(cfg.CFG["download_dir"]).is_dir()
    assert cfg.CFG["download_dir"].startswith(str(tmp_path))


def test_defaults_are_all_present(tmp_path, monkeypatch):
    cfg = load_config(monkeypatch, tmp_path / "h")
    for key in ("host", "port", "download_dir", "connections", "fragment_workers",
                "max_active_jobs", "ffmpeg_location", "js_runtimes",
                "cookies_from_browser", "token", "speed_limit_kbps",
                "require_token"):
        assert key in cfg.CFG
    assert cfg.DEFAULTS["js_runtimes"] == ""      # blank means auto-detect
    assert cfg.DEFAULTS["require_token"] == "auto"
    assert cfg.is_loopback(cfg.DEFAULTS["host"])  # nothing is published by default


def test_save_load_round_trip(tmp_path, monkeypatch):
    home = tmp_path / "h"
    cfg = load_config(monkeypatch, home)

    cfg.CFG["connections"] = 16
    cfg.CFG["speed_limit_kbps"] = 512
    cfg.CFG["js_runtimes"] = "node:/usr/local/bin/node"
    cfg.CFG["download_dir"] = str(tmp_path / "elsewhere")
    cfg.save(cfg.CFG)

    on_disk = json.loads((home / "config.json").read_text())
    assert on_disk["connections"] == 16
    assert on_disk["js_runtimes"] == "node:/usr/local/bin/node"

    again = cfg.load()
    assert again["connections"] == 16
    assert again["speed_limit_kbps"] == 512
    assert again["download_dir"] == str(tmp_path / "elsewhere")
    assert (tmp_path / "elsewhere").is_dir()


def test_token_is_stable_across_loads(tmp_path, monkeypatch):
    cfg = load_config(monkeypatch, tmp_path / "h")
    first = cfg.CFG["token"]
    assert cfg.load()["token"] == first
    assert cfg.load()["token"] == first


def test_tokens_differ_between_homes(tmp_path, monkeypatch):
    a = load_config(monkeypatch, tmp_path / "a")
    b = load_config(monkeypatch, tmp_path / "b")
    assert a.CFG["token"] != b.CFG["token"]


def test_grab_home_isolation(tmp_path, monkeypatch):
    a = load_config(monkeypatch, tmp_path / "a")
    b = load_config(monkeypatch, tmp_path / "b")

    a.CFG["connections"] = 3
    a.save(a.CFG)
    b.CFG["connections"] = 9
    b.save(b.CFG)

    assert a.CONFIG_PATH == tmp_path / "a" / "config.json"
    assert b.CONFIG_PATH == tmp_path / "b" / "config.json"
    assert json.loads(a.CONFIG_PATH.read_text())["connections"] == 3
    assert json.loads(b.CONFIG_PATH.read_text())["connections"] == 9
    assert a.load()["connections"] == 3       # writing b left a alone


def test_state_path_lives_in_grab_home(tmp_path, monkeypatch):
    cfg = load_config(monkeypatch, tmp_path / "h")
    assert cfg.STATE_PATH == tmp_path / "h" / "state.json"
    assert cfg.APP_DIR == tmp_path / "h"


def test_nested_grab_home_is_created(tmp_path, monkeypatch):
    cfg = load_config(monkeypatch, tmp_path / "deep" / "er" / "still")
    assert cfg.APP_DIR.is_dir()


def test_corrupt_config_falls_back_to_defaults(tmp_path, monkeypatch):
    home = tmp_path / "h"
    home.mkdir()
    (home / "config.json").write_text("{not json at all", encoding="utf-8")

    cfg = load_config(monkeypatch, home)
    assert cfg.CFG["connections"] == cfg.DEFAULTS["connections"]
    assert cfg.CFG["token"]                     # a fresh one was minted and saved
    assert json.loads((home / "config.json").read_text())["token"] == cfg.CFG["token"]


def test_unknown_keys_survive_a_round_trip(tmp_path, monkeypatch):
    home = tmp_path / "h"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({
        "token": "keep-me", "download_dir": str(tmp_path / "dl"), "future_key": 42,
    }), encoding="utf-8")

    cfg = load_config(monkeypatch, home)
    assert cfg.CFG["future_key"] == 42
    assert cfg.CFG["token"] == "keep-me"
    assert cfg.CFG["host"] == "127.0.0.1"       # default filled in around it


@pytest.mark.parametrize("value", ["", "   ", "\n\t", None, 0, [], True])
def test_blank_token_is_replaced(tmp_path, monkeypatch, value):
    """A token of spaces, or of the wrong type, would otherwise leave a daemon
    that believes it is locked and compares against nothing."""
    home = tmp_path / "h"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({
        "token": value, "download_dir": str(tmp_path / "dl"),
    }), encoding="utf-8")

    cfg = load_config(monkeypatch, home)
    assert isinstance(cfg.CFG["token"], str) and len(cfg.CFG["token"]) >= 24
    assert cfg.CFG["token"].strip() == cfg.CFG["token"]
    # minted once and written back, or the next start would hand out a new one
    assert json.loads((home / "config.json").read_text())["token"] == cfg.CFG["token"]
    assert cfg.token_ok(cfg.CFG, cfg.CFG["token"]) is True

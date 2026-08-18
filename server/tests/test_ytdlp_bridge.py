"""Format normalising and runtime detection. Nothing here calls yt-dlp itself."""
import pytest

import ytdlp_bridge as ytb

MB = 1024 * 1024

# one video, listed the way YouTube lists them: a legacy muxed stream, three
# video-only tracks in different codec families and four audio-only tracks
INFO = {
    "title": "Demo",
    "formats": [
        {"format_id": "18", "vcodec": "avc1.42001E", "acodec": "mp4a.40.2",
         "height": 360, "fps": 30, "ext": "mp4", "filesize": 5 * MB, "tbr": 700,
         "protocol": "https"},
        {"format_id": "137", "vcodec": "avc1.640028", "acodec": "none",
         "height": 1080, "fps": 30, "ext": "mp4", "filesize": 40 * MB, "tbr": 4000,
         "protocol": "https"},
        {"format_id": "248", "vcodec": "vp09.00.40.08", "acodec": "none",
         "height": 1080, "fps": 30, "ext": "webm", "filesize": 30 * MB, "tbr": 3000,
         "protocol": "https"},
        {"format_id": "271", "vcodec": "av01.0.08M.08", "acodec": "none",
         "height": 1440, "fps": 60, "ext": "mp4", "filesize_approx": 80 * MB,
         "tbr": 8000, "protocol": "https"},
        {"format_id": "136-lo", "vcodec": "avc1.4d401f", "acodec": "none",
         "height": 1080, "fps": 30, "ext": "mp4", "filesize": 20 * MB, "tbr": 2000},
        {"format_id": "251", "vcodec": "none", "acodec": "opus", "abr": 160,
         "ext": "webm", "filesize": 3 * MB, "protocol": "https"},
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128,
         "ext": "m4a", "filesize": 2 * MB, "protocol": "https"},
        {"format_id": "250", "vcodec": "none", "acodec": "opus", "abr": 70,
         "ext": "webm"},
        {"format_id": "249", "vcodec": "none", "acodec": "opus", "abr": 50,
         "ext": "webm", "filesize": MB},
        {"format_id": "sb0", "vcodec": "none", "acodec": "none", "height": 0},
    ],
}


@pytest.fixture(scope="module")
def choices():
    return ytb._build_choices(INFO)


def row(choices, selector):
    return next(c for c in choices if c["selector"] == selector)


# ---------------------------------------------------------------- choices

def test_rows_are_ordered_best_video_first_then_audio(choices):
    assert [c["selector"] for c in choices] == [
        "271+251", "137+251", "248+251", "18", "251", "140", "250"]
    assert [c["type"] for c in choices] == ["video"] * 4 + ["audio"] * 3


def test_video_only_tracks_are_paired_with_the_best_audio(choices):
    best = row(choices, "137+251")
    assert best["muxed"] is False
    assert best["acodec"] == "aac"          # it gets merged into an mp4
    assert best["ext"] == "mp4"
    assert best["filesize"] == 43 * MB      # video + the audio it is paired with


def test_a_muxed_track_stands_alone(choices):
    muxed = row(choices, "18")
    assert muxed["muxed"] is True
    assert muxed["height"] == 360
    assert muxed["ext"] == "mp4"
    assert muxed["acodec"] == "aac"
    assert muxed["filesize"] == 5 * MB      # not summed with anything


def test_approximate_sizes_are_used(choices):
    assert row(choices, "271+251")["filesize"] == 83 * MB


def test_one_row_per_height_and_codec_family(choices):
    assert not [c for c in choices if c["selector"].startswith("136-lo")]
    families = [(c["height"], c["vcodec"]) for c in choices if c["type"] == "video"]
    assert families == [(1440, "av1"), (1080, "h264"), (1080, "vp9"), (360, "h264")]


def test_labels(choices):
    assert row(choices, "271+251")["label"] == "1440p60 · 2K"
    assert row(choices, "137+251")["label"] == "1080p"
    assert row(choices, "18")["label"] == "360p"


def test_audio_rows_are_the_three_loudest(choices):
    audio = [c for c in choices if c["type"] == "audio"]
    assert [c["label"] for c in audio] == [
        "Audio · 160 kbps", "Audio · 128 kbps", "Audio · 70 kbps"]
    assert [c["acodec"] for c in audio] == ["opus", "aac", "opus"]
    assert [c["ext"] for c in audio] == ["webm", "m4a", "webm"]
    assert audio[2]["filesize"] is None     # that one never advertised a size
    assert all(c["height"] is None and c["muxed"] is False for c in audio)


def test_video_only_stays_alone_when_there_is_no_audio_track():
    info = {"formats": [f for f in INFO["formats"] if f.get("vcodec") != "none"]}
    out = ytb._build_choices(info)
    assert row(out, "137")["filesize"] == 40 * MB
    assert not [c for c in out if "+" in c["selector"]]


def test_formats_without_codec_information_are_dropped():
    out = ytb._build_choices({"formats": [
        {"format_id": "x", "height": 720},
        {"format_id": "y"},
        {"height": 1080, "vcodec": "avc1"},        # no id, unusable
    ]})
    assert out == []


def test_no_formats_at_all():
    assert ytb._build_choices({}) == []
    assert ytb._build_choices({"formats": None}) == []


@pytest.mark.parametrize("codec,family", [
    ("avc1.640028", "h264"), ("h264", "h264"), ("av01.0.08M.08", "av1"),
    ("vp09.00.40.08", "vp9"), ("vp9", "vp9"), ("hev1.1.6.L93", "h265"),
    ("hvc1.2", "h265"), ("mp4a.40.2", "aac"), ("aac", "aac"), ("opus", "opus"),
    ("mp3", "mp3"), ("", "—"), (None, "—"), ("none", "none"),
    ("wackocodec.9", "wackocodec"),
])
def test_codec_family(codec, family):
    assert ytb._codec_family(codec) == family


@pytest.mark.parametrize("fmt,label", [
    ({"height": 2160, "fps": 60}, "2160p60 · 4K"),
    ({"height": 2160, "fps": 30}, "2160p · 4K"),
    ({"height": 1440, "fps": 30}, "1440p · 2K"),
    ({"height": 1080, "fps": 59.94}, "1080p60"),
    ({"height": 720, "fps": 29.97}, "720p"),
    ({"height": None, "format_note": "tiny"}, "tiny"),
    ({}, "video"),
])
def test_label(fmt, label):
    assert ytb._label(fmt) == label


def test_sum_sizes_needs_every_part():
    assert ytb._sum_sizes({"filesize": 10}, {"filesize_approx": 5}) == 15
    assert ytb._sum_sizes({"filesize": 10}, {}) is None


# ---------------------------------------------------------------- url sniffing

@pytest.mark.parametrize("url", [
    "https://cdn.example.com/a/b/movie.mp4",
    "https://cdn.example.com/a/b/MOVIE.MP4",
    "https://cdn.example.com/clip.mkv?token=abc&x=1",
    "https://files.example.com/setup.exe",
    "https://files.example.com/archive.7z",
    "https://files.example.com/song.m4a?dl=1",
    "https://files.example.com/book.pdf",
])
def test_looks_like_direct_file(url):
    assert ytb.looks_like_direct_file(url) is True


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://vimeo.com/12345",
    "https://example.com/mp4",
    "https://example.com/video.mp4x",
    "https://example.com/a.mp4/b",
    "https://example.com/page.html",
])
def test_does_not_look_like_a_direct_file(url):
    assert ytb.looks_like_direct_file(url) is False


# ---------------------------------------------------------------- runtimes

def which_map(monkeypatch, found: dict):
    monkeypatch.setattr(ytb.shutil, "which",
                        lambda cmd, *a, **kw: found.get(cmd))


def test_configured_runtimes_win_over_detection(monkeypatch):
    which_map(monkeypatch, {"deno": "/usr/bin/deno"})
    got = ytb.detect_js_runtimes({"js_runtimes": "node:/opt/bin/node"})
    assert got == {"node": {"path": "/opt/bin/node"}}
    assert ytb.active_js_runtime({"js_runtimes": "node:/opt/bin/node"}) == "node"


def test_configured_runtimes_may_omit_the_path(monkeypatch):
    got = ytb.detect_js_runtimes({"js_runtimes": "deno, node:/opt/bin/node"})
    assert got == {"deno": {"path": None}, "node": {"path": "/opt/bin/node"}}


def test_detection_follows_yt_dlps_own_priority(monkeypatch):
    which_map(monkeypatch, {"node": "/usr/local/bin/node", "qjs": "/usr/bin/qjs",
                            "deno": "/opt/deno"})
    cfg = {"js_runtimes": ""}
    assert ytb.detect_js_runtimes(cfg) == {
        "deno": {"path": "/opt/deno"},
        "node": {"path": "/usr/local/bin/node"},
        "quickjs": {"path": "/usr/bin/qjs"},
    }
    assert ytb.active_js_runtime(cfg) == "deno"


def test_node_alone_is_still_a_runtime(monkeypatch):
    which_map(monkeypatch, {"node": "/usr/local/bin/node"})
    assert ytb.active_js_runtime({}) == "node"


def test_no_runtime_anywhere(monkeypatch):
    which_map(monkeypatch, {})
    assert ytb.detect_js_runtimes({}) == {}
    assert ytb.active_js_runtime({}) == ""


def test_base_opts_hands_yt_dlp_the_api_shape(monkeypatch):
    """The CLI takes "node:/path" strings; the Python API only takes dicts."""
    which_map(monkeypatch, {"node": "/usr/local/bin/node"})
    opts = ytb._base_opts({})
    assert opts["js_runtimes"] == {"node": {"path": "/usr/local/bin/node"}}


def test_base_opts_leaves_js_runtimes_alone_when_nothing_is_installed(monkeypatch):
    which_map(monkeypatch, {})
    assert "js_runtimes" not in ytb._base_opts({})


def test_base_opts_carries_the_rest_of_the_config(monkeypatch):
    which_map(monkeypatch, {})
    opts = ytb._base_opts({"ffmpeg_location": "/opt/ff",
                           "cookies_from_browser": "chrome"})
    assert opts["ffmpeg_location"] == "/opt/ff"
    assert opts["cookiesfrombrowser"] == ("chrome",)
    assert opts["quiet"] is True and opts["ignoreerrors"] is False


def test_base_opts_skips_empty_extras(monkeypatch):
    which_map(monkeypatch, {})
    opts = ytb._base_opts({"ffmpeg_location": "", "cookies_from_browser": ""})
    assert "ffmpeg_location" not in opts
    assert "cookiesfrombrowser" not in opts


# ---------------------------------------------------------------- ffmpeg

def test_ffmpeg_location_pointing_at_the_binary(tmp_path, monkeypatch):
    which_map(monkeypatch, {})
    exe = tmp_path / "ffmpeg"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert ytb.ffmpeg_path({"ffmpeg_location": str(exe)}) == str(exe)


def test_ffmpeg_location_pointing_at_a_folder(tmp_path, monkeypatch):
    exe = tmp_path / "ffmpeg"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert ytb.ffmpeg_path({"ffmpeg_location": str(tmp_path)}) == str(exe)


def test_ffmpeg_falls_back_to_the_path(monkeypatch):
    which_map(monkeypatch, {"ffmpeg": "/usr/bin/ffmpeg"})
    assert ytb.ffmpeg_path({"ffmpeg_location": "/nowhere"}) == "/usr/bin/ffmpeg"
    assert ytb.ffmpeg_path({}) == "/usr/bin/ffmpeg"


def test_ffmpeg_missing(monkeypatch):
    which_map(monkeypatch, {})
    assert ytb.ffmpeg_path({}) == ""
    assert ytb.ffmpeg_path({"ffmpeg_location": "   "}) == ""


# ---------------------------------------------------------------- messages

def test_explain_403_without_a_runtime_names_the_real_cause(monkeypatch):
    which_map(monkeypatch, {})
    msg = ytb.explain("ERROR: unable to download video data: HTTP Error 403: Forbidden", {})
    assert "no JavaScript runtime is installed" in msg
    assert "ERROR:" not in msg


def test_explain_403_with_a_runtime_blames_the_expiry(monkeypatch):
    which_map(monkeypatch, {"deno": "/usr/bin/deno"})
    msg = ytb.explain("HTTP Error 403: Forbidden", {})
    assert "expires" in msg
    assert "JavaScript runtime" not in msg


def test_explain_keeps_the_first_line_only(monkeypatch):
    which_map(monkeypatch, {})
    assert ytb.explain("ERROR: Video unavailable\nstack\ntrace", {}) == "Video unavailable"
    assert len(ytb.explain("x" * 600, {})) == 300


@pytest.mark.parametrize("msg,worth", [
    ("HTTP Error 403: Forbidden", True),
    ("ERROR: Requested format is not available", True),
    ("This video is DRM protected", False),
    ("Private video. Sign in if you've been granted access", False),
    ("Video unavailable", False),
    ("members-only content", False),
    ("Unable to connect to the server", False),
])
def test_worth_retrying_with_another_player_client(msg, worth):
    assert ytb._worth_retrying(msg) is worth

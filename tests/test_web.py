"""The settings and photo page: auth, uploads, path checks, config edits, main-loop hand-off."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest
from PIL import Image

from inkydash.app import App
from inkydash.config import ConfigError, parse_config
from inkydash.web import safe_name

from .conftest import NOW, config_dict
from .test_app import settle

TOKEN = "correct-horse-battery"


@pytest.fixture
def app(tmp_path, photos, monkeypatch):
    monkeypatch.setattr("inkydash.web.time.sleep", lambda s: None)
    data = config_dict(photos)
    data["buttons"] = {"enabled": False}
    data["web"] = {"enabled": True, "host": "127.0.0.1", "port": 0, "token": "${WEB_TOKEN}"}
    monkeypatch.setenv("WEB_TOKEN", TOKEN)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")
    a = App(str(cfg), driver="file", out_dir=str(tmp_path / "out"))
    a.running = True
    a._sync_web()
    assert a.web is not None
    yield a
    a.web.stop()
    a.executor.shutdown(wait=True)


class Client:
    def __init__(self, port: int, token: str | None = TOKEN):
        self.base = f"http://127.0.0.1:{port}"
        self.headers = {"X-Requested-With": "inky-dash"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    def call(self, method: str, path: str, body=None, raw: bytes | None = None, headers=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={**self.headers, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def json(self, method: str, path: str, body=None, **kw):
        status, data, _ = self.call(method, path, body, **kw)
        return status, json.loads(data) if data else None


def jpeg(size=(900, 600), color=(200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def drain(app):
    while not app.events.empty():
        app._handle_event(app.events.get_nowait())


# ---------------------------------------------------------------- config model
def test_enabled_needs_a_token():
    with pytest.raises(ConfigError, match="needs a 'token'"):
        parse_config(config_dict(web={"enabled": True}))
    with pytest.raises(ConfigError, match="at least 8"):
        parse_config(config_dict(web={"enabled": True, "token": "short"}))
    assert parse_config(config_dict()).web.enabled is False


def test_safe_name():
    assert safe_name("../../etc/passwd") == "passwd"
    assert safe_name("C:\\Users\\me\\IMG 0001.JPG") == "IMG 0001"
    assert safe_name("vacances été!.heic") == "vacances _t"
    assert safe_name("...") == "photo"


# ---------------------------------------------------------------- auth
def test_api_needs_login(app):
    anon = Client(app.web.port, token=None)
    assert anon.json("GET", "/api/status")[0] == 401
    assert anon.call("GET", "/")[0] == 200                       # the page itself loads
    assert anon.json("POST", "/api/login", {"token": "nope-nope"})[0] == 401
    status, _, headers = anon.call("POST", "/api/login", {"token": TOKEN})
    assert status == 200
    cookie = headers["Set-Cookie"].split(";")[0]
    assert TOKEN not in cookie                                    # the cookie isn't the token
    assert anon.json("GET", "/api/status", headers={"Cookie": cookie})[0] == 200


def test_writes_need_the_csrf_header(app):
    c = Client(app.web.port)
    c.headers.pop("X-Requested-With")
    assert c.json("POST", "/api/action", {"action": "refresh"})[0] == 403


def test_status(app):
    status, s = Client(app.web.port).json("GET", "/api/status")
    assert status == 200
    assert {"name": "photos", "type": "gallery"} in s["screens"]
    assert s["photos"].endswith("photos")


# ---------------------------------------------------------------- photos
def test_upload_list_thumb_delete(app, photos):
    c = Client(app.web.port)
    status, r = c.json("POST", "/api/photos?name=../Holiday%20pic.JPG", raw=jpeg())
    assert status == 201 and r["path"] == "Holiday pic.jpg"
    assert (photos / "Holiday pic.jpg").is_file()
    assert not list(photos.glob(".upload-*"))
    # same name again: a new file, never an overwrite
    assert c.json("POST", "/api/photos?name=Holiday%20pic.jpg", raw=jpeg())[1]["path"] == "Holiday pic-1.jpg"

    listed = [p["path"] for p in c.json("GET", "/api/photos")[1]["photos"]]
    assert "Holiday pic.jpg" in listed

    status, data, headers = c.call("GET", "/api/thumb?f=Holiday%20pic.jpg")
    assert status == 200 and headers["Content-Type"] == "image/jpeg"
    assert max(Image.open(io.BytesIO(data)).size) <= 320

    assert c.json("DELETE", "/api/photos?f=Holiday%20pic.jpg")[0] == 200
    assert not (photos / "Holiday pic.jpg").exists()


def test_upload_rejects_non_images_and_big_files(app, photos):
    c = Client(app.web.port)
    before = sorted(p.name for p in photos.iterdir())
    status, r = c.json("POST", "/api/photos?name=evil.jpg", raw=b"<?php echo 1; ?>")
    assert status == 415
    app.web.cfg.max_upload_mb = 1
    assert c.json("POST", "/api/photos?name=big.png", raw=b"\0" * (2 << 20))[0] == 413
    assert sorted(p.name for p in photos.iterdir()) == before


def test_upload_uses_the_real_format_for_the_extension(app, photos):
    buf = io.BytesIO()
    Image.new("RGB", (50, 50)).save(buf, "PNG")
    r = Client(app.web.port).json("POST", "/api/photos?name=photo.jpg", raw=buf.getvalue())[1]
    assert r["path"] == "photo.png"


def test_paths_cannot_escape_the_photo_folder(app, tmp_path):
    (tmp_path / "secret.jpg").write_bytes(jpeg())
    c = Client(app.web.port)
    for f in ("../secret.jpg", "..%2Fsecret.jpg", str(tmp_path / "secret.jpg"), "../config.json"):
        assert c.json("GET", f"/api/thumb?f={f}")[0] == 404
        assert c.json("DELETE", f"/api/photos?f={f}")[0] == 404
    assert (tmp_path / "secret.jpg").exists()


def test_show_now_pins_the_photo_through_the_main_loop(app, photos):
    c = Client(app.web.port)
    name = sorted(p.name for p in photos.iterdir())[2]
    assert c.json("POST", "/api/show", {"f": name})[0] == 202
    assert app.override is None                     # nothing happens off the main loop
    drain(app)
    assert app.override is not None and app.override.screen == "photos"
    state = app.store.screen("photos")
    assert state["current"].endswith(":" + name)
    # pinned to the slot it shows in: the schedule's own slot when photos is scheduled now,
    # else "override:photos" (show_photo uses the real clock)
    assert state["current"] in state["slots"].values()


def test_actions_are_queued_and_checked(app):
    c = Client(app.web.port)
    assert c.json("POST", "/api/action", {"action": "shutdown"})[0] == 400
    assert c.json("POST", "/api/action", {"action": "goto:nope"})[0] == 400
    assert c.json("POST", "/api/action", {"action": "goto:weather"})[0] == 202
    assert app.events.get_nowait() == "action:goto:weather"


# ---------------------------------------------------------------- config
def test_config_edit_validates_backs_up_and_reloads(app, tmp_path):
    c = Client(app.web.port)
    cfg = tmp_path / "config.json"
    status, current = c.json("GET", "/api/config")
    assert status == 200 and current["text"] == cfg.read_text(encoding="utf-8")

    bad = current["text"].replace('"default_screen": "photos"', '"default_screen": "nope"')
    status, r = c.json("PUT", "/api/config", {"text": bad, "mtime": current["mtime"]})
    assert status == 200 and not r["ok"] and any("default_screen" in e for e in r["errors"])
    assert cfg.read_text(encoding="utf-8") == current["text"]

    good = "// edited on the web\n" + current["text"].replace('"default_screen": "photos"',
                                                             '"default_screen": "weather"')
    status, r = c.json("PUT", "/api/config", {"text": good, "mtime": current["mtime"]})
    assert r["ok"] and (tmp_path / r["backup"]).read_text(encoding="utf-8") == current["text"]
    assert cfg.read_text(encoding="utf-8") == good
    assert app.events.get_nowait() == "config-changed"

    # a stale editor can't overwrite newer changes
    assert c.json("PUT", "/api/config", {"text": current["text"], "mtime": current["mtime"]})[0] == 409

    app.last_config_check = 1e12
    app._handle_event("config-changed")
    app._check_config()
    assert app.config.default_screen == "weather"


def test_invalid_config_at_startup_keeps_the_page(tmp_path, monkeypatch):
    data = config_dict(tmp_path / "photos", default_screen="nope")
    data["web"] = {"enabled": True, "port": 0, "host": "127.0.0.1", "token": TOKEN}
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(data), encoding="utf-8")
    a = App(str(cfg), driver="file", out_dir=str(tmp_path / "out"))
    try:
        assert a.errors and a.config.web.enabled
    finally:
        a.executor.shutdown(wait=True)


def test_current_screen_image(app):
    c = Client(app.web.port)
    assert c.json("GET", "/api/status")[1]["shown"] is None
    assert c.call("GET", "/api/screen.png")[0] == 404
    from inkydash.render.theme import new_canvas

    app._show(new_canvas(app.renderer.size), "weather")
    shown = c.json("GET", "/api/status")[1]["shown"]
    assert shown["label"] == "weather" and shown["version"]
    status, data, headers = c.call("GET", f"/api/screen.png?v={shown['version']}")
    assert status == 200 and headers["Content-Type"] == "image/png"
    img = Image.open(io.BytesIO(data))
    assert img.mode == "RGB" and img.size == app.renderer.size


def test_unchanged_screen_after_restart_still_gets_a_picture(app):
    app.step(NOW)
    settle(app)
    (app.store.root / "current.png").unlink()
    app.shown.key = None                     # as after a restart: same hash, no refresh
    shown_before = app.backend.shown
    app.step(NOW)
    assert app.backend.shown == shown_before
    assert (app.store.root / "current.png").is_file()


# ---------------------------------------------------------------- several gallery folders
@pytest.fixture
def folders_app(tmp_path, photos, monkeypatch):
    """`photos` mixes photos/nature and photos/family; `family` shows only photos/family.
    The 5 fixture photos sit in photos/ itself, which no screen shows."""
    for sub in ("nature", "family"):
        (photos / sub).mkdir()
    (photos / "family" / "beach.jpg").write_bytes(jpeg())
    (photos / "nature" / "tree.jpg").write_bytes(jpeg(color=(30, 160, 30)))
    data = config_dict(photos)
    data["buttons"] = {"enabled": False}
    shots = data["screens"]["photos"].pop("source")
    data["screens"]["photos"]["sources"] = [f"{shots}/nature", f"{shots}/family"]
    data["screens"]["family"] = {"type": "gallery", "source": f"{shots}/family"}
    data["web"] = {"enabled": True, "host": "127.0.0.1", "port": 0, "token": TOKEN}
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")
    a = App(str(cfg), driver="file", out_dir=str(tmp_path / "out"))
    a.running = True
    a._sync_web()
    yield a
    a.web.stop()
    a.executor.shutdown(wait=True)


def test_photo_root_holds_every_gallery_folder(folders_app, photos):
    assert folders_app.web.photo_folder().resolve() == photos.resolve()


def test_folders_list_counts_and_screens(folders_app):
    fs = {f["path"]: f for f in Client(folders_app.web.port).json("GET", "/api/folders")[1]["folders"]}
    assert set(fs) == {"", "family", "nature"}
    assert fs[""] == {"path": "", "count": 5, "screens": [], "albums": []}   # not on any screen: the page warns
    assert fs["family"]["screens"] == ["photos", "family"] and fs["family"]["count"] == 1
    assert fs["nature"]["screens"] == ["photos"]
    photos = Client(folders_app.web.port).json("GET", "/api/photos")[1]["photos"]
    assert {"path": "family/beach.jpg", "folder": "family"}.items() <= next(
        p for p in photos if p["path"] == "family/beach.jpg").items()


def test_upload_into_existing_and_new_folders(folders_app, photos):
    c = Client(folders_app.web.port)
    assert c.json("POST", "/api/photos?name=kid.jpg&folder=family", raw=jpeg())[1]["path"] == "family/kid.jpg"
    assert (photos / "family" / "kid.jpg").is_file()
    r = c.json("POST", "/api/photos?name=alps.jpg&folder=trips/2026%20summer", raw=jpeg())[1]
    assert r["path"] == "trips/2026 summer/alps.jpg"
    for bad in ("../outside", ".hidden", "a/../../b", "we*ird"):
        assert c.json("POST", f"/api/photos?name=x.jpg&folder={bad}", raw=jpeg())[0] == 400, bad
    assert not (photos.parent / "outside").exists()


def test_show_now_prefers_the_most_specific_screen(folders_app, photos):
    c = Client(folders_app.web.port)
    assert c.json("POST", "/api/show", {"f": "family/beach.jpg"})[0] == 202
    drain(folders_app)
    assert folders_app.override.screen == "family"          # not "photos", though it's listed first
    c.json("POST", "/api/show", {"f": "nature/tree.jpg"})
    drain(folders_app)
    assert folders_app.override.screen == "photos"


# ---------------------------------------------------------------- settings form
def test_schema_has_form_hints():
    from inkydash.config import json_schema

    s = json_schema()
    d = s["$defs"]
    assert s["properties"]["default_screen"]["x-ref"] == "screens"
    assert d["Rule"]["properties"]["screen"]["x-ref"] == "screens"
    assert d["Rule"]["properties"]["screens"]["x-ref"] == "screens"
    assert d["QuietOptions"]["properties"]["show"]["x-ref"] == "screens"
    assert d["NavigationOptions"]["properties"]["from"]["x-ref"] == "locations"
    assert d["NavigationOptions"]["properties"]["to"]["x-ref"] == "locations"
    assert d["WeatherOptions"]["properties"]["location"]["x-ref"] == "locations"
    assert s["properties"]["off_days"]["items"]["x-widget"] == "off-day"
    assert d["DisplayConfig"]["properties"]["min_refresh_interval"]["x-widget"] == "duration"
    assert d["When"]["properties"]["until"]["anyOf"][0]["x-widget"] == "time"
    assert d["NavigationOptions"]["properties"]["forecast"]["items"]["x-widget"] == "offset"


def test_schema_endpoint(app):
    assert Client(app.web.port, token=None).json("GET", "/api/schema")[0] == 401
    status, r = Client(app.web.port).json("GET", "/api/schema")
    assert status == 200
    assert "Config" not in r["schema"]["$defs"] and "screens" in r["schema"]["properties"]
    assert "Europe/Brussels" in r["timezones"]
    assert {"en", "fr", "nl"} <= set(r["languages"])


def test_parse_endpoint(app):
    c = Client(app.web.port)
    assert c.json("POST", "/api/config/parse", {"text": '{"a": 1, "b": [1, 2,],}'})[1] == {
        "data": {"a": 1, "b": [1, 2]}, "comments": False}
    r = c.json("POST", "/api/config/parse", {"text": '{\n  // note\n  "a": "x//y" /* c */\n}'})[1]
    assert r == {"data": {"a": "x//y"}, "comments": True}
    assert "errors" in c.json("POST", "/api/config/parse", {"text": '{"a": '})[1]
    assert "errors" in c.json("POST", "/api/config/parse", {"text": "[1, 2]"})[1]


def test_settings_script_is_served(app):
    anon = Client(app.web.port, token=None)
    status, body, headers = anon.call("GET", "/settings.js")
    assert status == 200 and headers["Content-Type"].startswith("text/javascript")
    assert b"window.settings" in body
    assert anon.call("GET", "/web/__init__.py")[0] == 404
    assert anon.call("GET", "/__init__.py")[0] == 404


def test_config_mtime_survives_javascript_numbers(app):
    """Nanosecond mtimes don't fit in a JS number (2**53); a rounded one must not block saving."""
    c = Client(app.web.port)
    current = c.json("GET", "/api/config")[1]
    assert isinstance(current["mtime"], str)
    status, r = c.json("PUT", "/api/config", {"text": current["text"] + "\n", "mtime": current["mtime"]})
    assert status == 200 and r["ok"] and isinstance(r["mtime"], str)


def test_folders_report_their_albums(tmp_path, photos, monkeypatch):
    for sub in ("family", "nature"):
        (photos / sub).mkdir()
    data = config_dict(photos)
    data["buttons"] = {"enabled": False}
    data["albums"] = {"fam": {"path": str(photos / "family")}, "wild": {"path": str(photos / "nature")}}
    data["screens"]["photos"] = {"type": "gallery", "albums": ["fam", "wild"]}
    data["web"] = {"enabled": True, "host": "127.0.0.1", "port": 0, "token": TOKEN}
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(data), encoding="utf-8")
    a = App(str(cfg), driver="file", out_dir=str(tmp_path / "out"))
    a.running = True
    a._sync_web()
    try:
        fs = {f["path"]: f for f in Client(a.web.port).json("GET", "/api/folders")[1]["folders"]}
        assert fs["family"]["albums"] == ["fam"] and fs["family"]["screens"] == ["photos"]
        assert fs["nature"]["albums"] == ["wild"] and fs[""]["albums"] == []
        (photos / "family" / "a.jpg").write_bytes(jpeg())
        Client(a.web.port).json("POST", "/api/show", {"f": "family/a.jpg"})
        drain(a)
        assert a.store.screen("photos")["current"] == "folder:fam:a.jpg"
    finally:
        a.web.stop()
        a.executor.shutdown(wait=True)


# ---------------------------------------------------------------- schedule overview
def test_schedule_overview(app):
    c = Client(app.web.port)
    status, s = c.json("GET", "/api/schedule?days=7")
    assert status == 200 and len(s["days"]) == 7
    rows = s["rows"]
    assert rows and all(r["end"] > r["start"] for r in rows)
    assert all(a["end"] == b["start"] for a, b in zip(rows, rows[1:], strict=False))   # no gaps
    screens = set(app.config.screens)
    assert all(set(r["screens"]) <= screens for r in rows)
    # one row per rule activation: the evening rotation and the 30 min weather refreshes are each one row
    evenings = [r for r in rows if r["rule"] == "evening"]
    assert len(evenings) == 7 and evenings[0]["screens"] == ["weather", "photos"]
    assert evenings[0]["detail"] == "rotates every 20m"
    daytime = [r for r in rows if r["rule"] == "weather-daytime"]
    assert daytime[0]["detail"] == "refresh every 30m" and daytime[0]["time"] == "06:00"
    # the commute rule shows on weekdays only (fewer in a week with holidays)
    from datetime import date

    commute_days = {r["day"] for r in rows if r["rule"] == "weekday-commute"}
    assert 1 <= len(commute_days) <= 5
    assert all(date.fromisoformat(d).weekday() < 5 for d in commute_days)
    assert s["override"] is None and s["paused"] is False


def test_schedule_reports_a_manual_override(app):
    from inkydash.app import utcnow

    app.do_action("goto:status", "weather", utcnow())
    s = Client(app.web.port).json("GET", "/api/schedule")[1]
    assert len(s["days"]) == 1
    assert s["override"]["screen"] == "status" and s["override"]["until"]
    assert Client(app.web.port).json("GET", "/api/schedule?days=x")[0] == 400

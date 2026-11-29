"""Schedule rules with `expires`, and removing them from config.json (`remove_expired_rules`)."""

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from inkydash import jsonc
from inkydash.config import parse_config
from inkydash.config_edit import expired_rules, remove_expired_rules, remove_rules
from inkydash.scheduler import Scheduler

from .conftest import config_dict

TZ = ZoneInfo("Europe/Brussels")


def at(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=TZ)


PREVIEW = {"name": "preview", "when": {"every": "day", "at": "01:30", "until": "02:15"}, "screen": "weather",
           "expires": "2026-11-23T02:00"}


def with_preview(**extra):
    d = config_dict()
    d["schedule"].append(dict(PREVIEW))
    d.update(extra)
    return d


# ---------------------------------------------------------------- scheduler
def test_expires_cuts_the_window_and_stops_later_triggers():
    s = Scheduler(parse_config(with_preview()), TZ)
    assert s.decide(at(2026, 11, 23, 1, 45)).rule == "preview"
    assert s.decide(at(2026, 11, 23, 2, 0)).rule == "night"        # cut at 02:00, not 02:15
    assert s.decide(at(2026, 11, 24, 1, 45)).rule == "night"       # doesn't fire again
    assert s.next_wake(at(2026, 11, 23, 1, 45)) == at(2026, 11, 23, 2, 0)


def test_expires_with_an_offset_is_taken_as_is():
    d = with_preview()
    d["schedule"][-1]["expires"] = "2026-11-23T00:45:00+00:00"     # 01:45 in Brussels
    s = Scheduler(parse_config(d), TZ)
    assert s.decide(at(2026, 11, 23, 1, 40)).rule == "preview"
    assert s.decide(at(2026, 11, 23, 1, 50)).rule == "night"


def test_expired_rules_lists_only_past_ones():
    cfg = parse_config(with_preview())
    assert expired_rules(cfg, at(2026, 11, 23, 1, 59), TZ) == []
    assert expired_rules(cfg, at(2026, 11, 23, 2, 0), TZ) == ["preview"]


# ---------------------------------------------------------------- text edits
JSONC = """{
  // my dashboard
  "default_screen": "photos",
  "schedule": [
    // first
    { "name": "a", "when": { "every": "day", "at": "06:00" }, "screen": "x" },
    {
      "name": "b",   /* inline */
      "when": { "every": "day", "at": "07:00" },
      "screen": "x"
    },
    { "name": "c", "when": { "every": "day", "at": "08:00" }, "screen": "x" },  // trailing note
  ],
  "screens": { "x": { "name": "not a rule" } }
}
"""


def names(text):
    return [r["name"] for r in jsonc.loads(text)["schedule"]]


@pytest.mark.parametrize("drop,left", [
    ({"a"}, ["b", "c"]), ({"b"}, ["a", "c"]), ({"c"}, ["a", "b"]),
    ({"a", "b"}, ["c"]), ({"b", "c"}, ["a"]), ({"a", "c"}, ["b"]), ({"a", "b", "c"}, []),
])
def test_remove_rules_keeps_everything_else(drop, left):
    out = remove_rules(JSONC, drop)
    assert names(out) == left
    assert "// my dashboard" in out and '"screens": { "x": { "name": "not a rule" } }' in out
    assert jsonc.loads(out)["default_screen"] == "photos"


def test_remove_rules_ignores_names_elsewhere():
    assert remove_rules(JSONC, {"not a rule"}) == JSONC


def test_remove_middle_rule_is_a_clean_cut():
    out = remove_rules(JSONC, {"b"})
    assert '"name": "b"' not in out and "/* inline */" not in out
    assert '"screen": "x" },\n    { "name": "c"' in out


# ---------------------------------------------------------------- the file
def test_remove_expired_rules_rewrites_the_file_with_a_backup(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps(with_preview(), indent=2), encoding="utf-8")
    cfg = parse_config(json.loads(p.read_text()))
    assert remove_expired_rules(p, cfg, at(2026, 11, 23, 1, 0), TZ) == []
    assert not list(tmp_path.glob("*.bak"))

    assert remove_expired_rules(p, cfg, at(2026, 11, 23, 2, 30), TZ) == ["preview"]
    assert "preview" not in names(p.read_text())
    (bak,) = tmp_path.glob("config.json.20261123-0230.bak")
    assert "preview" in names(bak.read_text())
    assert not list(tmp_path.glob(".config.json.*"))


def test_app_removes_expired_rules_when_enabled(tmp_path, photos, mock_http):
    from inkydash.app import App

    for enabled in (False, True):
        d = config_dict(photos)
        d["schedule"].append(dict(PREVIEW))
        d["buttons"] = {"enabled": False}
        d["remove_expired_rules"] = enabled
        p = tmp_path / f"config-{enabled}.json"
        p.write_text(json.dumps(d, indent=2), encoding="utf-8")
        app = App(str(p), driver="file", out_dir=str(tmp_path / "out"))
        try:
            app._remove_expired_rules(datetime(2026, 11, 23, 3, 0, tzinfo=UTC))
            assert ("preview" in names(p.read_text())) is not enabled
            assert ("preview" in [r.name for r in app.config.schedule]) is not enabled
        finally:
            app.executor.shutdown(wait=True)

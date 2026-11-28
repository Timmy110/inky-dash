"""Every screen renders in both orientations and in two languages, palette-pure, with
recorded-style provider responses (no network)."""

import pytest

from inkydash.config import parse_config
from inkydash.providers.registry import Providers
from inkydash.render_service import RenderService
from inkydash.state import StateStore

from .conftest import NOW, config_dict


def service(tmp_path, photos, orientation="landscape", language="en", **overrides) -> RenderService:
    data = config_dict(photos, **overrides)
    data["display"] = {"orientation": orientation}
    data["locale"] = {"language": language}
    config = parse_config(data)
    store = StateStore(tmp_path / "state")
    return RenderService(config, Providers(config, store.root), store)


@pytest.mark.parametrize("orientation", ["landscape", "portrait"])
@pytest.mark.parametrize("language", ["en", "nl"])
@pytest.mark.parametrize("screen", ["weather", "to-work", "photos", "status", "night"])
def test_screens_render(tmp_path, photos, mock_http, screen, orientation, language):
    rs = service(tmp_path, photos, orientation, language)
    r = rs.render(screen, NOW, "slot-1")
    w, h = (800, 480) if orientation == "landscape" else (480, 800)
    assert r.image.size == (w, h)
    assert r.image.mode == "P"
    lo, hi = r.image.getextrema()
    assert hi <= 5
    assert r.seconds < 10


@pytest.mark.parametrize("view", ["overview", "hourly", "daily"])
def test_weather_views(tmp_path, photos, mock_http, view):
    rs = service(tmp_path, photos)
    r = rs.render("weather", NOW, "s", {"view": view})
    assert r.frame.meta["view"] == view


def test_weather_flex_blocks_by_priority(tmp_path, photos, mock_http):
    from inkydash.screens.weather import Data, Weather

    rs = service(tmp_path, photos)
    opts = rs.options("weather")
    ctx = rs.context("weather", NOW)
    data = Weather()._load(ctx, opts, "home")
    assert isinstance(data, Data) and data.fc and data.air
    # rain in the next 2 h, UV 6.5 ≥ 6, grass pollen moderate, AQI 59 > 40, sun always
    assert Weather()._relevant_blocks(ctx, opts, data) == ["rain_nowcast", "uv", "pollen", "air_quality", "sun"]
    assert [w.event for w in data.warnings] == ["Wind", "Rain"]


def test_weather_shows_stale_data_when_offline(tmp_path, photos, mock_http, monkeypatch):
    import httpx

    from inkydash.screens.weather import Weather

    rs = service(tmp_path, photos)
    rs.render("weather", NOW, "s")
    mock_http.routes.clear()
    mock_http.route().mock(side_effect=httpx.ConnectError("offline"))
    monkeypatch.setattr("inkydash.providers.cache.time.sleep", lambda s: None)
    for key in list(rs.providers.cache._mem):
        t, v = rs.providers.cache._mem[key]
        rs.providers.cache._mem[key] = (t - 7200, v)  # older than the TTL
    data = Weather()._load(rs.context("weather", NOW), rs.options("weather"), "home")
    assert data.fc is not None and data.stale_since is not None
    assert rs.render("weather", NOW, "s2").image.mode == "P"


def test_navigation_live_alternatives_and_selection(tmp_path, photos, mock_http):
    from inkydash.screens.navigation import _next_route

    rs = service(tmp_path, photos)
    view: dict = {}
    r = rs.render("to-work", NOW, "s", view)
    assert r.frame.meta == {"provider": "tomtom", "live": True, "routes": 2}  # 3rd route too slow
    assert view["selected"] == 0
    ctx = rs.context("to-work", NOW, "s", view)
    assert _next_route(ctx, rs.options("to-work"))
    rs.render("to-work", NOW, "s", view)
    assert view["selected"] == 1
    # a refresh keeps the selection by geometry
    rs.render("to-work", NOW, "s2", view)
    assert view["selected"] == 1


def test_navigation_falls_back_to_osrm_without_keys(tmp_path, photos, mock_http):
    data_overrides = {"providers": {"tiles": {"style": "none"}}}
    rs = service(tmp_path, photos, **data_overrides)
    r = rs.render("to-work", NOW, "s")
    assert r.frame.meta["provider"] == "osrm" and r.frame.meta["live"] is False


def test_alert_delay(tmp_path, photos, mock_http):
    from inkydash.screens.navigation import check_alert_delay

    rs = service(tmp_path, photos)
    assert check_alert_delay(rs.context("to-work", NOW), rs.options("to-work")) == 600


def test_quiet_renders_the_wrapped_screen(tmp_path, photos, mock_http):
    rs = service(tmp_path, photos)
    a = rs.render("night", NOW, "slot-n")
    b = rs.render("photos", NOW, "slot-n")
    assert a.hash == b.hash


@pytest.mark.parametrize("orientation", ["landscape", "portrait"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_weather_overview_themes(tmp_path, photos, mock_http, orientation, theme):
    data = config_dict(photos)
    data["display"] = {"orientation": orientation}
    data["screens"]["weather"]["theme"] = theme
    config = parse_config(data)
    store = StateStore(tmp_path / "state")
    rs = RenderService(config, Providers(config, store.root), store)
    r = rs.render("weather", NOW, "s")
    assert r.frame.meta["theme"] == theme
    assert r.frame.overlay is not None and r.frame.image.mode == "RGB"
    assert r.image.mode == "P" and r.image.getextrema()[1] <= 5


def test_weather_auto_theme_follows_the_sun(tmp_path, photos, mock_http):
    from .conftest import forecast_json

    rs = service(tmp_path, photos)
    assert rs.render("weather", NOW, "s").frame.meta["theme"] == "light"   # fixture: is_day = 1
    night = forecast_json()
    night["current"]["is_day"] = 0
    mock_http.get(url__startswith="https://api.open-meteo.com/v1/forecast").mock(
        return_value=__import__("httpx").Response(200, json=night))
    rs2 = service(tmp_path / "b", photos)
    assert rs2.render("weather", NOW, "s").frame.meta["theme"] == "dark"


def test_weather_stats_swap_in_rain_and_pollen(tmp_path, photos, mock_http):
    from inkydash.screens.weather import Weather

    rs = service(tmp_path, photos)
    opts, ctx = rs.options("weather"), rs.context("weather", NOW)
    data = Weather()._load(ctx, opts, "home")
    icons = [i[0] for i in Weather()._stat_items(ctx, opts, data)]
    # rain in the next 2 h replaces pressure; moderate grass pollen replaces visibility; UV 6.5 ≥ 6 → "max"
    assert icons == ["sunrise", "sunset", "wind", "humidity", "rain", "uv", "pollen", "air_quality"]
    labels = {i[0]: i[1] for i in Weather()._stat_items(ctx, opts, data)}
    assert labels["uv"] == ctx.t("weather.uv_max")


@pytest.mark.parametrize("orientation", ["landscape", "portrait"])
def test_weather_chart_marks_adverse_weather(tmp_path, photos, mock_http, orientation):
    from inkydash.screens.weather import Weather

    rs = service(tmp_path, photos, orientation)
    opts, ctx = rs.options("weather"), rs.context("weather", NOW)
    data = Weather()._load(ctx, opts, "home")
    hours = Weather()._hours(data.fc, ctx.now, 24)
    marks = Weather()._chart_marks(ctx, opts, data.fc, hours)
    assert marks and all(0 <= m.first <= m.last < 24 for m in marks)
    first = marks[0].labels[0]
    assert "~" in first and "h" in first
    if orientation == "landscape":
        assert first.split(" ")[0] in {"Thunder", "Snow", "Rain", "Showers", "Fog"}
    assert rs.render("weather", NOW, "s").image.getextrema()[1] <= 5

    data_off = config_dict(photos)
    data_off["screens"]["weather"]["blocks"] = {"forecast_alerts": False}
    data_off["display"] = {"orientation": orientation}
    cfg = parse_config(data_off)
    rs2 = RenderService(cfg, Providers(cfg, (tmp_path / "s2")), StateStore(tmp_path / "s2"))
    assert Weather()._chart_marks(rs2.context("weather", NOW), rs2.options("weather"), data.fc, hours) == []


def test_weather_rejects_unknown_alert_kinds(photos):
    data = config_dict(photos)
    data["screens"]["weather"]["alert_kinds"] = ["hail"]
    with pytest.raises(Exception, match="unknown alert kinds"):
        parse_config(data)

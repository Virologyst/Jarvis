"""The weather tool, against fake Bureau of Meteorology files (no network)."""
from __future__ import annotations

import asyncio
import ftplib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jarvis_brain.persona import SYSTEM_PROMPT  # noqa: E402
from jarvis_brain.tools import REQUEST_TOOLS, ToolBox  # noqa: E402
from jarvis_brain.weather import Weather, WeatherError  # noqa: E402

TOWNS = """<?xml version="1.0"?><product><amoc>
<issue-time-local tz="EST">2026-12-09T09:19:04+10:00</issue-time-local></amoc><forecast>
<area aac="QLD_FA001" description="Queensland" type="region"/>
<area aac="QLD_PT001" description="Brisbane" type="location">
 <forecast-period index="0" start-time-local="2026-12-09T09:19:04+10:00">
  <element type="air_temperature_maximum" units="Celsius">30</element>
  <text type="precis">Showers. Storm developing.</text>
  <text type="probability_of_precipitation">60%</text></forecast-period>
 <forecast-period index="1" start-time-local="2026-12-10T00:00:00+10:00">
  <element type="air_temperature_minimum" units="Celsius">22</element>
  <element type="air_temperature_maximum" units="Celsius">34</element>
  <text type="precis">Possible storm.</text>
  <text type="probability_of_precipitation">20%</text></forecast-period>
 <forecast-period index="2" start-time-local="2026-12-11T00:00:00+10:00">
  <element type="precipitation_range">0 to 1 mm</element>
  <element type="air_temperature_minimum" units="Celsius">23</element>
  <element type="air_temperature_maximum" units="Celsius">33</element>
  <text type="precis">Possible afternoon storm.</text></forecast-period>
 <forecast-period index="3" start-time-local="2026-12-12T00:00:00+10:00">
  <text type="precis">Partly cloudy.</text></forecast-period>
</area>
<area aac="QLD_PT002" description="Ipswich" type="location">
 <forecast-period index="0" start-time-local="2026-12-09T09:19:04+10:00">
  <element type="air_temperature_maximum" units="Celsius">33</element>
  <text type="precis">Storm developing.</text></forecast-period></area>
</forecast></product>"""

CITY = """<?xml version="1.0"?><product><forecast>
<area description="Brisbane" type="location"><forecast-period start-time-local="2026-12-09T00:00:00+10:00"/></area>
<area aac="QLD_ME001" description="Brisbane" type="metropolitan">
 <forecast-period index="0" start-time-local="2026-12-09T00:00:00+10:00">
  <text type="forecast">A thunderstorm likely in the afternoon, possibly severe.</text>
  <text type="uv_alert">UV Index predicted to reach 12 [Extreme]</text></forecast-period>
</area></forecast></product>"""

OBS = """<?xml version="1.0"?><product><observations>
<station description="Brisbane" stn-name="BRISBANE">
 <period index="0" time-local="2026-12-09T14:00:00+10:00"><level>
  <element type="apparent_temp">33.0</element>
  <element type="air_temperature">29.2</element>
  <element type="rel-humidity">68</element>
  <element type="wind_dir">NE</element>
  <element type="wind_spd_kmh">7</element>
  <element type="gust_kmh">13</element>
  <element type="rainfall">0.0</element></level></period></station>
</observations></product>"""

SYDNEY = """<?xml version="1.0"?><product><amoc>
<issue-time-local>2026-12-09T05:00:00+11:00</issue-time-local></amoc><forecast>
<area description="Sydney" type="location">
 <forecast-period index="0" start-time-local="2026-12-09T05:00:00+11:00">
  <element type="air_temperature_maximum">26</element>
  <text type="precis">Sunny.</text></forecast-period></area></forecast></product>"""


def run(coro):
    return asyncio.run(coro)


class FakeBom:
    def __init__(self, files):
        self.files = files
        self.calls = []

    async def __call__(self, name):
        self.calls.append(name)
        reply = self.files.get(name)
        if isinstance(reply, BaseException):
            raise reply
        if reply is None:
            raise ftplib.error_perm("550 no such file")
        return reply.encode()


QLD = {"IDQ11295.xml": TOWNS, "IDQ10095.xml": CITY, "IDQ60920.xml": OBS}


def test_forecast_now_and_detail_for_the_usual_place():
    bom = FakeBom(QLD)
    out = run(Weather("Brisbane", fetch=bom).report("", 3))
    assert out.startswith("[Bureau of Meteorology, Brisbane (QLD), forecast issued 9:19 am")
    assert ("Now (Brisbane station, 2:00 pm" in out and "29.2 degrees" in out
            and "feels like 33" in out and "wind NE 7 km/h, gusting 13" in out)
    assert "max 30 degrees, Showers. Storm developing, chance of rain 60%." in out
    assert "possibly severe" in out and "UV: UV Index predicted to reach 12 [Extreme]" in out
    assert "22 to 34 degrees, Possible storm, chance of rain 20%." in out
    assert "rain 0 to 1 mm" in out and "Partly cloudy" not in out      # only 3 days


def test_cached_names_and_days():
    clock = [0.0]
    bom = FakeBom(QLD)
    w = Weather("Brisbane", fetch=bom, now=lambda: clock[0])
    out = run(w.report("ipswich", 1))
    assert "Ipswich (QLD)" in out and "max 33 degrees" in out and "Now (" not in out
    run(w.report("Brisbane", 99))
    assert bom.calls.count("IDQ11295.xml") == 1                         # kept 15 minutes
    clock[0] = 16 * 60
    run(w.report("Brisbane", 1))
    assert bom.calls.count("IDQ11295.xml") == 2


def test_other_states_and_unknown_places():
    bom = FakeBom({**QLD, "IDN11060.xml": SYDNEY})
    out = run(Weather(fetch=bom).report("Sydney", 2, "New South Wales"))
    assert "Sydney (NSW)" in out and "max 26 degrees, Sunny." in out
    assert "IDQ11295.xml" not in bom.calls
    # Not named: Queensland first, then the other states (missing files are skipped)
    out = run(Weather(fetch=FakeBom({**QLD, "IDN11060.xml": SYDNEY})).report("Sydney"))
    assert "Sydney (NSW)" in out
    out = run(Weather(fetch=FakeBom(QLD)).report("Brisbaen"))
    assert "no forecast for 'Brisbaen'" in out and "Close names: Brisbane" in out


def test_bureau_problems_are_said_plainly():
    down = Weather(fetch=FakeBom({"IDQ11295.xml": OSError("refused")}))
    try:
        run(down.report("Brisbane"))
    except WeatherError as e:
        assert "couldn't reach the Bureau" in str(e)
    else:  # pragma: no cover
        raise AssertionError("expected WeatherError")
    garbled = Weather(fetch=FakeBom({"IDQ11295.xml": "<not xml"}))
    try:
        run(garbled.report("Brisbane"))
    except WeatherError as e:
        assert "couldn't read" in str(e)


def test_weather_tool_through_the_toolbox_and_prompt():
    async def no_card(card):  # pragma: no cover
        raise AssertionError("weather never needs a card")

    tools = ToolBox(None, no_card, weather=Weather("Brisbane", fetch=FakeBom(QLD)))
    out = run(tools.run("weather", {"place": "", "days": "two", "state": ""}))
    assert "Brisbane (QLD)" in out and "22 to 34" in out and "23 to 33" in out   # "two": default 3
    out = run(ToolBox(None, no_card, weather=Weather(fetch=FakeBom({}))).run(
        "weather", {"place": "x"}))
    assert "couldn't reach the Bureau" in out
    assert run(ToolBox(None, no_card).run("weather", {})) == (
        "The weather service isn't connected here.")
    tool = next(t for t in REQUEST_TOOLS if t.get("name") == "weather")
    assert not tool.get("defer_loading")                      # always at hand
    prompt = " ".join(SYSTEM_PROMPT.split())
    assert "use the weather tool (the Bureau of Meteorology) for every weather question" in prompt


# --- Spoken severe weather warnings -----------------------------------------------------------

def warning(title, areas=(("QLD_PW015", "Southeast Coast"),), text="Locations which may be "
            "affected include Brisbane, Ipswich and Logan.", kind="W"):
    area_xml = "".join(f'<area aac="{a}" description="{d}" type="public-district"/>'
                       for a, d in areas)
    return (f'<?xml version="1.0"?><product><amoc><product-type>{kind}</product-type>'
            f'<issue-time-local>2026-12-09T15:05:00+10:00</issue-time-local></amoc>'
            f'<warning><warning-info><text type="warning_title">{title}</text>'
            f'<text type="preamble">{text}</text></warning-info>{area_xml}</warning></product>')


TOWNS_WITH_DISTRICT = TOWNS.replace(
    '<area aac="QLD_PT001" description="Brisbane" type="location">',
    '<area aac="QLD_PW015" description="Southeast Coast" type="public-district"/>'
    '<area aac="QLD_PT001" description="Brisbane" type="location" parent-aac="QLD_PW015">')


def make_watcher(tmp_path, files, deliver_ok=True):
    from jarvis_brain.weather import WarningWatcher
    said = []

    async def deliver(a):
        said.append(a)
        return deliver_ok

    files["IDQ11295.xml"] = TOWNS_WITH_DISTRICT
    bom = FakeBom(files)                 # the same dict: a test changes what the Bureau has

    async def listing():
        return ["IDQ60920.xml", *files]

    w = WarningWatcher(Weather("Brisbane", fetch=bom), deliver, tmp_path / "warn.json",
                       listing=listing, fetch=bom)
    return w, said, files


def test_a_new_warning_for_the_usual_place_is_said_once(tmp_path):
    files = {"IDQ21033.xml": warning("Severe Thunderstorm Warning for Southeast Coast"),
             "IDQ20831.xml": warning("Minor Flood Warning for the Moonie River",
                                     areas=(("QLD_RC123", "Moonie River"),), text="Far away."),
             "IDQ20999.xml": warning("Not a warning", kind="F")}
    w, said, _ = make_watcher(tmp_path, files)
    run(w.check())
    assert len(said) == 1
    assert said[0].text == ("[concerned] Sir, a weather warning from the Bureau of Meteorology: "
                            "Severe Thunderstorm Warning for Southeast Coast.")
    assert "concerns Brisbane" in said[0].note and "Ipswich and Logan" in said[0].note
    run(w.check())
    assert len(said) == 1                                     # not again
    # Remembered across a restart
    w2, said2, _ = make_watcher(tmp_path, files)
    run(w2.check())
    assert said2 == []


def test_upgrades_and_cancellations_are_said_and_old_ones_forgotten(tmp_path):
    files = {"IDQ21033.xml": warning("Severe Thunderstorm Warning for Southeast Coast")}
    w, said, files = make_watcher(tmp_path, files)
    run(w.check())
    files["IDQ21033.xml"] = warning("Very Dangerous Thunderstorm Warning for Southeast Coast")
    run(w.check())
    assert "Very Dangerous" in said[-1].text
    files["IDQ21033.xml"] = warning("Cancellation of Severe Thunderstorm Warning")
    run(w.check())
    assert said[-1].text == ("Sir, the Bureau has called off a weather warning: Cancellation of "
                             "Severe Thunderstorm Warning.")
    del files["IDQ21033.xml"]
    run(w.check())
    assert w.seen == {}


def test_matched_by_name_ended_unsaid_and_retried_without_a_terminal(tmp_path):
    files = {"IDQ20700.xml": warning("Flood Warning for the Brisbane River",
                                     areas=(("QLD_RC001", "Brisbane River"),), text=""),
             "IDQ20701.xml": warning("Final Flood Warning for the Logan River",
                                     areas=(("QLD_RC002", "Logan River"),),
                                     text="Brisbane residents unaffected.")}
    w, said, _ = make_watcher(tmp_path, files, deliver_ok=False)
    run(w.check())
    assert [a.text for a in said] == [
        "[concerned] Sir, a weather warning from the Bureau of Meteorology: Flood Warning for "
        "the Brisbane River."]                                # the Final one is never said
    run(w.check())
    assert len(said) == 2                                     # nobody heard it: tried again


def test_warning_alerts_can_be_switched_off(monkeypatch):
    from jarvis_brain.weather import ALERTS_VAR
    assert ALERTS_VAR == "JARVIS_WEATHER_ALERTS"


REAL_LAYOUT = """<?xml version="1.0" encoding="UTF-8"?><product><amoc><identifier>IDQ21033</identifier>
<issue-time-local tz="EST">2026-12-09T16:04:28+10:00</issue-time-local><product-type>W</product-type>
</amoc><warning><warning-info>
  <text type="warning_title">
      <p>Severe Thunderstorm Warning</p>
  </text>
  <text type="warning_area_summary">
      <p>parts of Darling Downs and Granite Belt and Southeast Coast Forecast Districts.</p>
      <p/>
  </text>
  <text type="warning_phenomena_summary"><p>for DAMAGING WINDS, LARGE HAILSTONES and HEAVY RAINFALL</p></text>
  <text type="warning_advice"><p>Emergency services advise people to:</p><p>* Close doors and windows.</p></text>
</warning-info><area aac="QLD_PW015" description="Southeast Coast" type="public-district"/></warning></product>"""


def test_the_bureaus_paragraph_layout_is_read_and_said_in_full(tmp_path):
    """The real files put every text in <p> paragraphs: the title must not fall back to the
    product code ("a weather warning: IDQ21033")."""
    from jarvis_brain.weather import parse_warning
    w = parse_warning("IDQ21033", REAL_LAYOUT.encode())
    assert w.title == "Severe Thunderstorm Warning"
    assert w.said == ("Severe Thunderstorm Warning for damaging winds, large hailstones and heavy "
                      "rainfall, in parts of Darling Downs and Granite Belt and Southeast Coast "
                      "Forecast Districts")
    assert "Close doors and windows." in w.text
    brisbane = REAL_LAYOUT.replace(
        "</warning-info>", '<text type="warning"><p>Locations which may be affected include '
        'Brisbane, Ipswich and Logan.</p></text></warning-info>')
    watcher, said, _ = make_watcher(tmp_path, {"IDQ21033.xml": brisbane})
    run(watcher.check())
    assert said[0].text.endswith("Severe Thunderstorm Warning for damaging winds, large "
                                 "hailstones and heavy rainfall, in parts of Darling Downs and "
                                 "Granite Belt and Southeast Coast Forecast Districts.")
    assert "IDQ21033" not in said[0].text


def test_only_warnings_that_name_brisbane_or_moorooka_are_said(tmp_path):
    """The two warnings of 9 Dec 2026 that were said but shouldn't have been: one for the whole
    Southeast Coast district whose towns were Toowoomba to Clifton, and one listed under the
    "Greater Brisbane and Surrounds" region but for Dalby, Toowoomba and the Lockyer Valley."""
    toowoomba = REAL_LAYOUT.replace(
        "</warning-info>", '<text type="warning"><p>Locations which may be affected include '
        'Toowoomba, Oakey, Pittsworth, Millmerran and Clifton.</p></text></warning-info>')
    metro = ('<?xml version="1.0"?><product><amoc><product-type>W</product-type></amoc>'
             '<warning><warning-info><text type="warning_title"><p>Severe Thunderstorm Warning'
             '</p></text></warning-info>'
             '<area aac="QLD_ME004" description="Greater Brisbane and Surrounds" '
             'type="metropolitan"><area aac="QLD_ME008" phase="NEW" description="Dalby" '
             'type="metropolitan"/><area aac="QLD_ME010" phase="NEW" description="Toowoomba " '
             'type="metropolitan"/></area></warning></product>')
    moorooka = metro.replace('description="Dalby"', 'description="Moorooka"')
    watcher, said, _ = make_watcher(tmp_path, {"IDQ21033.xml": toowoomba, "IDQ21035.xml": metro,
                                               "IDQ21036.xml": moorooka})
    run(watcher.check())
    assert len(said) == 1 and said[0].text.endswith("Severe Thunderstorm Warning.")
    assert "Moorooka" in said[0].note

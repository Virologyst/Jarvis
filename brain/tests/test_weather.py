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

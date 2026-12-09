# Weather

Jarvis answers weather questions from the Bureau of Meteorology: "will it rain today?", "what's
the forecast for the weekend?", "how hot is it in Melbourne?".

Code: `brain/jarvis_brain/weather.py`, tool `weather` in `tools.py` (always loaded, like the time
and tasks). Tests: `brain/tests/test_weather.py`.

## Where the data comes from

The Bureau's public anonymous FTP feeds (`ftp.bom.gov.au/anon/gen/fwo`), the products it
publishes for anyone to use. No key or account:

| State | Town forecasts (7 days) | Detailed city forecast | Observations |
|---|---|---|---|
| QLD | IDQ11295 | IDQ10095 (Brisbane: storms, severe weather, UV) | IDQ60920 |
| NSW and ACT | IDN11060 | | IDN60920 |
| VIC | IDV10753 | | IDV60920 |
| SA | IDS10044 | | IDS60920 |
| WA | IDW14199 | | IDW60920 |
| TAS | IDT16710 | | IDT60920 |
| NT | IDD10207 | | IDD60920 |

All checked against the live server on 2026-12-09. Files are kept for 15 minutes, so a follow-up
question doesn't download them again. The Bureau's app API (`api.weather.bom.gov.au`) refuses
programs, so it isn't used.

## The tool

`weather` (place, days 1 to 7 (default 3), state): the forecast issue time, current conditions
from the weather station of the same name when there is one (temperature, feels like, humidity,
wind and gusts, rain since 9am), then each day's low and high, summary, chance of rain and
expected rainfall. For Brisbane it adds the Bureau's detailed words (storms, severe weather, UV).

- An empty place means the usual place: `JARVIS_WEATHER_PLACE` in the brain's `.env`
  (default Brisbane).
- Places are looked up in Queensland first, then the other states, unless a state is given.
- The Bureau forecasts only for towns and suburbs with their own forecast. For anywhere else the
  tool says so, with close spellings, and Jarvis tries the nearest larger town or suburb.

The brain log says `weather: Bureau of Meteorology, usual place Brisbane` at start-up.

## Spoken warnings

`WarningWatcher` (in `weather.py`) checks the Bureau's current Queensland warnings every 5
minutes: every `IDQ2xxxx.xml` file in the public folder whose product type is a warning (severe
thunderstorm, flood, cyclone, fire weather and so on). A warning concerns Sir only when it
names one of `JARVIS_WEATHER_ALERT_PLACES` (default `Brisbane, Greater Brisbane, Moorooka`, plus
the usual place) in its title, the areas actually under warning, or its text ("Locations which
may be affected include Brisbane..."), or covers the usual place's own forecast area
(`QLD_PT001`). Being in the same district isn't enough (a Southeast Coast warning for Toowoomba
isn't said), nor is a parent region: in a metropolitan warning only the areas the Bureau marks
as warned count, not "Greater Brisbane and Surrounds" above them. Then J says, on every terminal as soon as it's free:

> Sir, a weather warning from the Bureau of Meteorology: Severe Thunderstorm Warning for ...

with the full warning kept in the announcement's note, so "tell me more" works. Rules:

- Said once. Said again only when the Bureau changes the title (an upgrade to "Very Dangerous
  Thunderstorm Warning"), and once more when it's cancelled or final, if it was said before.
- No quiet hours: a warning at night is still said.
- If no terminal is connected, it's tried again at the next check.
- What's been said is kept in `data/weather-warnings.json` (survives restarts); warnings the
  Bureau has taken down are forgotten.
- `JARVIS_WEATHER_ALERTS=off` in the brain's `.env` turns them off. The log says
  `weather warnings: spoken` at start-up and `weather warning said: ...` each time.

## Not yet

- Warnings for other states (the watcher follows the home state, Queensland).

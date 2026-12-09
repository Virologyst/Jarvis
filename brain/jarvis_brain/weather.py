"""Weather for Jarvis from the Bureau of Meteorology: forecasts, current conditions and warnings
in the forecast text.

Uses the Bureau's public anonymous FTP feeds (ftp.bom.gov.au/anon/gen/fwo), the products it
publishes for anyone to use: per state, a 7-day town forecast (temperatures, rain chance, a short
summary), the detailed capital-city forecast (storms, severe weather, UV) and the latest reading
from every weather station. No key or account. Files are kept for 15 minutes, so a follow-up
question doesn't download them again. Only reads; nothing about Sir is sent.

The Bureau's app API (api.weather.bom.gov.au) refuses programs, so it isn't used.
"""

from __future__ import annotations

import asyncio
import difflib
import ftplib
import io
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from .mail_watch import Announcement

log = logging.getLogger(__name__)

PLACE_VAR = "JARVIS_WEATHER_PLACE"        # where "the weather" means, unless Sir names a place
DEFAULT_PLACE = "Brisbane"
FTP_HOST = "ftp.bom.gov.au"
FTP_DIR = "/anon/gen/fwo/"
TIMEOUT_S = 15.0
MAX_BYTES = 8 * 1024 * 1024
CACHE_S = 15 * 60
MAX_DAYS = 7
DEFAULT_DAYS = 3

# Per state: the town forecasts (precis), the detailed capital-city forecast, and observations
STATES = {
    "QLD": {"towns": "IDQ11295", "city": "IDQ10095", "obs": "IDQ60920"},
    "NSW": {"towns": "IDN11060", "city": None, "obs": "IDN60920"},   # includes the ACT
    "VIC": {"towns": "IDV10753", "city": None, "obs": "IDV60920"},
    "SA": {"towns": "IDS10044", "city": None, "obs": "IDS60920"},
    "WA": {"towns": "IDW14199", "city": None, "obs": "IDW60920"},
    "TAS": {"towns": "IDT16710", "city": None, "obs": "IDT60920"},
    "NT": {"towns": "IDD10207", "city": None, "obs": "IDD60920"},
}
STATE_NAMES = {"queensland": "QLD", "qld": "QLD", "new south wales": "NSW", "nsw": "NSW",
               "act": "NSW", "canberra": "NSW", "victoria": "VIC", "vic": "VIC",
               "south australia": "SA", "sa": "SA", "western australia": "WA", "wa": "WA",
               "tasmania": "TAS", "tas": "TAS", "northern territory": "NT", "nt": "NT"}
HOME_STATE = "QLD"

Fetch = Callable[[str], Awaitable[bytes]]


class WeatherError(Exception):
    """Something Jarvis can say."""


async def ftp_fetch(name: str) -> bytes:
    """Download one product file from the Bureau's anonymous FTP."""
    def get() -> bytes:
        buf = io.BytesIO()
        with ftplib.FTP(FTP_HOST, timeout=TIMEOUT_S) as ftp:
            ftp.login()

            def write(chunk: bytes) -> None:
                if buf.tell() + len(chunk) > MAX_BYTES:
                    raise WeatherError("The Bureau's file was unexpectedly large.")
                buf.write(chunk)
            ftp.retrbinary("RETR " + FTP_DIR + name, write)
        return buf.getvalue()
    return await asyncio.wait_for(asyncio.to_thread(get), TIMEOUT_S + 5)


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", (name or "").lower())).strip()


def _num(text: str | None) -> str:
    """'29.0' -> '29', '29.2' -> '29.2'."""
    try:
        v = float(text or "")
    except ValueError:
        return ""
    return str(int(v)) if v == int(v) else f"{v:.1f}"


def _day_name(iso: str, today: datetime) -> str:
    try:
        d = datetime.fromisoformat(iso)
    except ValueError:
        return "?"
    delta = (d.date() - today.date()).days
    date = d.strftime("%A %-d %B") if os.name != "nt" else d.strftime("%A %#d %B")
    # The weekday and date every time, so "this weekend" needs no working out
    if delta == 0:
        return f"Today ({date})"
    if delta == 1:
        return f"Tomorrow ({date})"
    return date


def _time_said(iso: str) -> str:
    try:
        d = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    return d.strftime("%I:%M %p").lstrip("0").lower() + " " + (
        "today" if d.date() == datetime.now(d.tzinfo).date() else d.strftime("%a %d %b"))


class Weather:
    """The weather tool: forecast plus current conditions for a place."""

    def __init__(self, default_place: str = DEFAULT_PLACE, fetch: Fetch | None = None,
                 now: Callable[[], float] = time.monotonic):
        self.default_place = (default_place or DEFAULT_PLACE).strip()
        self._fetch = fetch or ftp_fetch
        self._now = now
        self._cache: dict[str, tuple[float, ET.Element]] = {}

    @classmethod
    def from_env(cls) -> "Weather":
        return cls(os.environ.get(PLACE_VAR) or DEFAULT_PLACE)

    async def _product(self, pid: str) -> ET.Element:
        hit = self._cache.get(pid)
        if hit and self._now() - hit[0] < CACHE_S:
            return hit[1]
        try:
            raw = await self._fetch(pid + ".xml")
        except WeatherError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            raise WeatherError("The Bureau of Meteorology took too long to answer; try again "
                               "in a moment.")
        except (OSError, EOFError, ftplib.Error) as e:
            log.warning("weather: %s %s", pid, e)
            raise WeatherError("I couldn't reach the Bureau of Meteorology just now.")
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            raise WeatherError("The Bureau sent back something I couldn't read.")
        self._cache[pid] = (self._now(), root)
        return root

    async def report(self, place: str = "", days: int = DEFAULT_DAYS, state: str = "") -> str:
        place = re.sub(r"\s+", " ", place or "").strip() or self.default_place
        days = max(1, min(MAX_DAYS, days))
        wanted = STATE_NAMES.get(_norm(state), (state or "").strip().upper())
        order = [wanted] if wanted in STATES else [HOME_STATE] + [s for s in STATES
                                                                  if s != HOME_STATE]
        found = None
        names: list[tuple[str, str]] = []
        for st in order:
            try:
                towns = await self._product(STATES[st]["towns"])
            except WeatherError:
                if st == order[0]:
                    raise
                continue
            areas = {_norm(a.get("description", "")): a for a in towns.iter("area")
                     if a.get("type") == "location"}
            names += [(a.get("description", ""), st) for a in areas.values()]
            area = areas.get(_norm(place))
            if area is not None:
                found = (st, area, towns)
                break
        if found is None:
            close = difflib.get_close_matches(_norm(place), [_norm(n) for n, _ in names], 4, 0.75)
            pretty = [n for n, _ in names if _norm(n) in close]
            hint = f" Close names: {', '.join(pretty)}." if pretty else ""
            return (f"The Bureau has no forecast for '{place}'.{hint} [It forecasts for towns and "
                    "suburbs with their own forecast; try the nearest larger town or suburb you "
                    "know of, or give the state.]")
        st, area, towns = found
        name = area.get("description", place)
        issued = towns.findtext(".//amoc/issue-time-local") or ""
        lines = [f"[Bureau of Meteorology, {name} ({st}), forecast issued {_time_said(issued)}.]"]
        now_line = await self._now_line(st, name)
        if now_line:
            lines.append(now_line)
        detail = await self._detail(st, name)
        today = datetime.now()
        for i, period in enumerate(area.findall("forecast-period")[:days]):
            start = period.get("start-time-local", "")
            try:
                today = datetime.now(datetime.fromisoformat(start).tzinfo)
            except ValueError:
                pass
            vals = {e.get("type"): (e.text or "").strip() for e in period.findall("element")}
            vals.update({t.get("type"): (t.text or "").strip() for t in period.findall("text")})
            lo, hi = vals.get("air_temperature_minimum"), vals.get("air_temperature_maximum")
            temps = (f"{lo} to {hi}" if lo and hi else f"max {hi}" if hi else
                     f"min {lo}" if lo else "")
            parts = [p for p in (temps and temps + " degrees", vals.get("precis", "").rstrip("."),
                                 vals.get("probability_of_precipitation") and
                                 f"chance of rain {vals['probability_of_precipitation']}",
                                 vals.get("precipitation_range") and
                                 f"rain {vals['precipitation_range']}") if p]
            line = f"{_day_name(start, today)}: " + ", ".join(parts) + "."
            more = detail.get(start[:10])
            if more:
                line += f" Detail: {more}"
            lines.append(line)
        return "\n".join(lines)

    async def _now_line(self, st: str, name: str) -> str:
        try:
            obs = await self._product(STATES[st]["obs"])
        except WeatherError:
            return ""
        stations = list(obs.iter("station"))
        pick = next((s for s in stations if _norm(s.get("description", "")) == _norm(name)), None)
        if pick is None:
            pick = next((s for s in stations
                         if _norm(s.get("description", "")).startswith(_norm(name) + " ")), None)
        if pick is None:
            return ""
        period = pick.find("period")
        if period is None:
            return ""
        v = {e.get("type"): (e.text or "").strip() for e in period.iter("element")}
        bits = []
        if v.get("air_temperature"):
            bits.append(f"{_num(v['air_temperature'])} degrees")
        if v.get("apparent_temp"):
            bits.append(f"feels like {_num(v['apparent_temp'])}")
        if v.get("rel-humidity"):
            bits.append(f"humidity {v['rel-humidity']}%")
        if v.get("wind_spd_kmh"):
            wind = f"wind {v.get('wind_dir', '')} {v['wind_spd_kmh']} km/h".replace("  ", " ")
            if v.get("gust_kmh"):
                wind += f", gusting {v['gust_kmh']}"
            bits.append(wind)
        if v.get("rainfall") not in (None, ""):
            bits.append(f"rain since 9am {_num(v['rainfall'])} mm")
        if not bits:
            return ""
        when = _time_said(period.get("time-local", ""))
        return f"Now ({pick.get('description')} station, {when}): " + ", ".join(bits) + "."

    async def _detail(self, st: str, name: str) -> dict[str, str]:
        """The detailed forecast words (storms, severe weather, UV) by date, where the Bureau
        writes one for this place."""
        pid = STATES[st]["city"]
        if not pid:
            return {}
        try:
            city = await self._product(pid)
        except WeatherError:
            return {}
        # The place's own words if it has them, else the metropolitan forecast of that name
        # (Brisbane's storm and UV words are on the metropolitan area, not the location)
        for kind in ("location", "metropolitan"):
            out = {}
            for area in city.iter("area"):
                if area.get("type") != kind or _norm(area.get("description", "")) != _norm(name):
                    continue
                for period in area.findall("forecast-period"):
                    texts = {t.get("type"): (t.text or "").strip() for t in period.findall("text")}
                    words = " ".join(p for p in (texts.get("forecast", ""),
                                                 texts.get("uv_alert") and
                                                 "UV: " + texts["uv_alert"]) if p)
                    if words:
                        out[period.get("start-time-local", "")[:10]] = words
            if out:
                return out
        return {}


# --- Severe weather warnings, spoken ---------------------------------------------------------------

ALERTS_VAR = "JARVIS_WEATHER_ALERTS"      # "off" stops the spoken warnings
# A warning is only said if it names one of these (its title, the areas actually under warning,
# or its text, e.g. "Locations which may be affected include Brisbane..."): being in the same
# forecast district (all of the Southeast Coast, out to Toowoomba) isn't enough
ALERT_PLACES_VAR = "JARVIS_WEATHER_ALERT_PLACES"
DEFAULT_ALERT_PLACES = "Brisbane, Greater Brisbane, Moorooka"
WARN_EVERY_S = 5 * 60
WARN_NOTE_CHARS = 3000
_ENDED = re.compile(r"^\s*(final|cancell?ation)\b", re.I)

List = Callable[[], Awaitable[list[str]]]


async def ftp_list() -> list[str]:
    """Every product file name in the Bureau's public folder."""
    def get() -> list[str]:
        with ftplib.FTP(FTP_HOST, timeout=TIMEOUT_S) as ftp:
            ftp.login()
            return [n.rsplit("/", 1)[-1] for n in ftp.nlst(FTP_DIR)]
    return await asyncio.wait_for(asyncio.to_thread(get), TIMEOUT_S + 10)


@dataclass
class BomWarning:
    pid: str
    title: str
    issued: str
    text: str
    areas: list[str]
    aacs: set[str]
    what: str = ""    # "for damaging winds and heavy rainfall"
    where: str = ""   # "parts of Southeast Coast Forecast District"

    @property
    def ended(self) -> bool:
        return bool(_ENDED.match(self.title))

    @property
    def said(self) -> str:
        """The warning in one spoken line: what it is, for what, and where."""
        line = self.title
        if self.what:
            line += " " + self.what
        if self.where:
            line += ", in " + self.where
        return line


def parse_warning(pid: str, raw: bytes) -> BomWarning | None:
    """A Bureau warning product, or None if the file isn't a warning."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    if (root.findtext("amoc/product-type") or "").strip() != "W":
        return None
    # The words are usually in <p> paragraphs inside each <text>, so take all of its text
    texts = [(t.get("type") or "", " ".join(" ".join(t.itertext()).split()))
             for t in root.iter("text")]
    first = {k: v for k, v in reversed(texts) if v}
    title = first.get("warning_title", "") or first.get("warning_headline", "") or pid
    what = first.get("warning_phenomena_summary", "").rstrip(". ")
    if what.isupper() or re.search(r"[A-Z]{4}", what):    # "for DAMAGING WINDS" -> lower case
        what = what.lower()
    if what and not what.startswith(("for ", "due to ")):
        what = "for " + what
    where = first.get("warning_area_summary", "").rstrip(". ")
    body = " ".join(v for k, v in texts if v and k != "warning_title")
    # Only the areas actually under warning: when the Bureau marks them (phase="NEW" and so on),
    # the unmarked ones are just the parent region ("Greater Brisbane and Surrounds" above a
    # warning for Toowoomba and the Lockyer Valley)
    every = [a for a in root.iter("area") if a.get("type") != "region"]
    warned = [a for a in every if a.get("phase")] or every
    areas = [" ".join(a.get("description", "").split()) for a in warned]
    return BomWarning(pid, title, root.findtext("amoc/issue-time-local") or "", body,
                      areas, {a.get("aac", "") for a in warned}, what, where)


class WarningWatcher:
    """Every few minutes, reads the Bureau's current warnings for the home state and says any
    new one that concerns Sir's usual place (named in it, or its forecast district): on every
    terminal, like an email announcement, with the full warning kept for "tell me more". A
    warning is said again only when the Bureau changes its title (an upgrade, say), and once
    more when it's cancelled. Remembered across restarts (data/weather-warnings.json)."""

    def __init__(self, weather: Weather, deliver: Callable[[object], Awaitable[bool]],
                 state_path, state: str = HOME_STATE, every_s: float = WARN_EVERY_S,
                 listing: List | None = None, fetch: Fetch | None = None):
        self.weather = weather
        self.deliver = deliver
        self.path = state_path
        self.state = state
        self.every_s = every_s
        self._list = listing or ftp_list
        self._fetch = fetch or ftp_fetch
        letter = STATES[state]["towns"][2]
        self._name = re.compile(rf"^ID{letter}2\d{{4}}\.xml$")
        self.seen: dict[str, str] = self._load()

    def _load(self) -> dict[str, str]:
        try:
            data = json.loads(open(self.path, encoding="utf-8").read())
            return {str(k): str(v) for k, v in data.items()}
        except (OSError, ValueError, AttributeError):
            return {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.seen, f, indent=1)
        except OSError as e:
            log.warning("weather warnings: can't save %s: %s", self.path, e)

    async def _where(self) -> tuple[str, set[str], list[str]]:
        """The usual place, its forecast codes and the names a warning for it would use."""
        place = self.weather.default_place
        wanted = os.environ.get(ALERT_PLACES_VAR, DEFAULT_ALERT_PLACES)
        names = list(dict.fromkeys([place, *(n.strip() for n in wanted.split(",") if n.strip())]))
        aacs: set[str] = set()
        try:
            towns = await self.weather._product(STATES[self.state]["towns"])
        except WeatherError:
            return place, aacs, names
        areas = {a.get("aac"): a for a in towns.iter("area")}
        here = next((a for a in areas.values() if a.get("type") == "location"
                     and _norm(a.get("description", "")) == _norm(place)), None)
        if here is not None:
            aacs.add(here.get("aac", ""))      # the place itself, never its whole district
        return place, aacs - {""}, names

    def concerns(self, w: BomWarning, aacs: set[str], names: list[str]) -> bool:
        if w.aacs & aacs:
            return True
        hay = " ".join([w.title, *w.areas, w.text])
        return any(re.search(rf"\b{re.escape(n)}\b", hay, re.I) for n in names if n)

    async def check(self) -> None:
        names_now = [n for n in await self._list() if self._name.match(n)]
        place, aacs, names = await self._where()
        current: set[str] = set()
        for name in sorted(names_now):
            pid = name[:-4]
            try:
                w = parse_warning(pid, await self._fetch(name))
            except (OSError, EOFError, ftplib.Error, asyncio.TimeoutError, WeatherError) as e:
                log.warning("weather warnings: %s %s", name, e)
                if pid in self.seen:
                    current.add(pid)       # couldn't read it this time; don't forget it
                continue
            if w is None or not self.concerns(w, aacs, names):
                continue
            current.add(pid)
            before = self.seen.get(pid)
            if before == w.title:
                continue
            if w.ended and before is None:
                self.seen[pid] = w.title   # ended before we ever said it: nothing to say
                continue
            if w.ended:
                text = f"Sir, the Bureau has called off a weather warning: {w.said}."
            else:
                text = (f"[concerned] Sir, a weather warning from the Bureau of Meteorology: "
                        f"{w.said}.")
            note = (f"[A Bureau of Meteorology warning that concerns {place}, issued "
                    f"{_time_said(w.issued)}. Areas: {', '.join(dict.fromkeys(w.areas))[:400]}. "
                    f"The warning: {w.text[:WARN_NOTE_CHARS]} For the forecast use weather.]")
            if await self.deliver(Announcement(text=text, note=note)):
                log.info("weather warning said: %s", w.title)
                self.seen[pid] = w.title
            # else no terminal to hear it: try again next time
        gone = set(self.seen) - current - {n[:-4] for n in names_now}
        for pid in gone:
            del self.seen[pid]
        self._save()

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a bad check mustn't stop later ones
                log.exception("weather warning check failed")
            await asyncio.sleep(self.every_s)

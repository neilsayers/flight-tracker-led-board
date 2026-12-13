"""Short weather forecast for the board's location, from the free MET Norway API (api.met.no, no key needed).

No hardware or drawing code here: fetch, parse, cache. The display asks `Forecast.get()` every frame; that never
waits on the network (a background thread refreshes the data now and then), and returns None until there is data."""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from typing import Callable, Optional

from . import data

log = logging.getLogger(__name__)

URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.4f}&lon={lon:.4f}"  # 4 decimals: their rule
REFRESH_SECS = 30 * 60   # met.no asks clients not to poll often; a forecast this short-range changes slowly
RETRY_SECS = 10 * 60     # after a failure
STALE_SECS = 4 * 3600    # after this long without a refresh, stop showing the old forecast

KINDS = ("clear", "fair", "partly", "cloud", "fog", "rain", "sleet", "snow", "thunder")


def classify(symbol: str) -> tuple[str, bool, str]:
    """met.no symbol code ('lightrain_day', 'partlycloudy_night') -> (kind, is_night, label for the display)."""
    night = symbol.endswith("_night")
    s = symbol.rsplit("_", 1)[0] if symbol.rsplit("_", 1)[-1] in ("day", "night", "polartwilight") else symbol
    strength = "Heavy " if s.startswith("heavy") else "Light " if s.startswith("light") else ""
    if "thunder" in s:
        return "thunder", night, "Thunderstorms"
    for word in ("snow", "sleet", "rain"):
        if word in s:
            noun = ("showers" if word == "rain" else word + " showers") if "showers" in s else word
            label = strength + noun
            return word, night, label[0].upper() + label[1:]
    if s == "fog":
        return "fog", night, "Fog"
    if s == "clearsky":
        return "clear", night, "Clear"
    if s == "fair":
        return "fair", night, "Fair"
    if s == "partlycloudy":
        return "partly", night, "Partly cloudy"
    return "cloud", night, "Cloudy"


def _when(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def parse(payload: dict, now: Optional[dt.datetime] = None) -> Optional[dict]:
    """met.no 'compact' forecast -> {temp, hi, lo (deg C), symbol, kind, night, label}, or None if unusable.
    temp is the nearest hour; hi/lo cover the next 24 hours; the symbol is the next six hours."""
    try:
        series = payload["properties"]["timeseries"]
        now = now or dt.datetime.now(dt.timezone.utc)
        rows = []
        for item in series:
            t = _when(item["time"])
            temp = item["data"]["instant"]["details"]["air_temperature"]
            rows.append((t, float(temp), item["data"]))
        rows = [r for r in rows if r[0] >= now - dt.timedelta(hours=1)]
        if not rows:
            return None
        first = rows[0]
        symbol = None
        for span in ("next_6_hours", "next_1_hours", "next_12_hours"):
            symbol = (first[2].get(span) or {}).get("summary", {}).get("symbol_code")
            if symbol:
                break
        if not symbol:
            return None
        day = [r[1] for r in rows if r[0] <= now + dt.timedelta(hours=24)] or [first[1]]
        kind, night, label = classify(symbol)
        return {"temp": round(first[1]), "hi": round(max(day)), "lo": round(min(day)),
                "symbol": symbol, "kind": kind, "night": night, "label": label}
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None


def fetch(lat: float, lon: float) -> Optional[dict]:
    try:
        return parse(data._get_json(URL.format(lat=lat, lon=lon)))
    except Exception as e:  # network, bad JSON, rate limit: all just "no forecast right now"
        log.warning("weather fetch failed: %s", e)
        return None


def to_unit(deg_c: int, unit: str) -> int:
    return round(deg_c * 9 / 5 + 32) if unit == "F" else deg_c


class Forecast:
    """Holds the latest forecast for one place and refreshes it in the background."""

    def __init__(self, fetcher: Callable[[float, float], Optional[dict]] = fetch, clock: Callable[[], float] = time.time,
                 threaded: bool = True):
        self._fetch, self._clock, self._threaded = fetcher, clock, threaded
        self._lock = threading.Lock()
        self._place: Optional[tuple] = None
        self._data: Optional[dict] = None
        self._ok_at = 0.0
        self._try_at = 0.0
        self._busy = False

    def get(self, lat, lon) -> Optional[dict]:
        if lat is None or lon is None:
            return None
        place = (round(float(lat), 4), round(float(lon), 4))
        now = self._clock()
        with self._lock:
            if place != self._place:   # the board was moved: forget the old place's forecast
                self._place, self._data, self._ok_at, self._try_at = place, None, 0.0, 0.0
            due = not self._busy and now - self._try_at >= (REFRESH_SECS if self._data else RETRY_SECS if self._try_at else 0)
            if due:
                self._busy, self._try_at = True, now
            fresh = self._data if self._data and now - self._ok_at < STALE_SECS else None
        if due:
            if self._threaded:
                threading.Thread(target=self._refresh, args=(place,), daemon=True).start()
            else:
                self._refresh(place)
                with self._lock:
                    fresh = self._data if self._data and self._clock() - self._ok_at < STALE_SECS else None
        return fresh

    def _refresh(self, place):
        result = self._fetch(*place)
        with self._lock:
            self._busy = False
            if result and place == self._place:
                self._data, self._ok_at = result, self._clock()

"""
actions/weather_report.py — the actual weather, as words JARVIS can say.

This tool used to open a Google search page and answer "Showing the weather", so the assistant never knew the weather
itself and nothing could act on it ("remind me to take an umbrella if it rains"). It now fetches the current conditions
and a three-day forecast from Open-Meteo (free, no key, no account). Only the city name is sent.

If the service cannot be reached it says so and opens the search page instead, without pretending to have data.
"""
from __future__ import annotations

import webbrowser
from urllib.parse import quote_plus

import requests

_GEO = "https://geocoding-api.open-meteo.com/v1/search"
_API = "https://api.open-meteo.com/v1/forecast"
_TIMEOUT = 8
_WMO = {0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
        51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
        61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
        71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light rain showers", 81: "rain showers",
        82: "violent rain showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorm",
        96: "thunderstorm with hail", 99: "thunderstorm with heavy hail"}
_DAY_WORDS = {"today": 0, "now": 0, "tonight": 0, "tomorrow": 1, "day after tomorrow": 2, "kal": 1, "aaj": 0, "parso": 2}


def describe(code) -> str:
    try:
        return _WMO.get(int(code), "unsettled weather")
    except (TypeError, ValueError):
        return "unknown conditions"


def locate(city: str) -> dict | None:
    r = requests.get(_GEO, params={"name": city, "count": 1, "language": "en"}, timeout=_TIMEOUT)
    r.raise_for_status()
    hits = (r.json() or {}).get("results") or []
    return hits[0] if hits else None


def fetch(lat: float, lon: float) -> dict:
    r = requests.get(_API, params={
        "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 3,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"}, timeout=_TIMEOUT)
    r.raise_for_status()
    return r.json()


def _day_line(label: str, daily: dict, i: int) -> str:
    try:
        rain = daily["precipitation_probability_max"][i]
        rain_txt = f", {rain}% chance of rain" if rain is not None else ""
        return (f"{label}: {describe(daily['weather_code'][i])}, {round(daily['temperature_2m_min'][i])} to "
                f"{round(daily['temperature_2m_max'][i])}°C{rain_txt}.")
    except (KeyError, IndexError, TypeError):
        return ""


def build_report(place: dict, data: dict, when: str = "today") -> str:
    where = ", ".join(x for x in (place.get("name"), place.get("admin1"), place.get("country")) if x)
    cur, daily = data.get("current") or {}, data.get("daily") or {}
    now = (f"Weather in {where} right now: {round(cur['temperature_2m'])}°C (feels like {round(cur['apparent_temperature'])}°C), "
           f"{describe(cur.get('weather_code'))}, humidity {cur.get('relative_humidity_2m')}%, wind {round(cur.get('wind_speed_10m') or 0)} km/h.")
    days = [_day_line(label, daily, i) for i, label in enumerate(("Today", "Tomorrow", "The day after"))]
    wanted = _DAY_WORDS.get((when or "today").strip().lower(), 0)
    if wanted:                                          # asked about a later day: lead with that day
        days = [days[wanted]] + [d for i, d in enumerate(days) if i != wanted]
        return " ".join(x for x in (days[0], now, *days[1:]) if x)
    return " ".join(x for x in (now, *days) if x)


def weather_action(
    parameters: dict,
    player=None,
    session_memory=None,
) -> str:
    parameters = parameters or {}
    city = parameters.get("city")
    when = parameters.get("time", "today")

    if not city or not isinstance(city, str) or not city.strip():
        msg = "Please specify the city for the weather report."
        _log(msg, player)
        return msg

    city = city.strip()
    when = (when or "today").strip() if isinstance(when, str) else "today"

    try:
        place = locate(city)
        if place is None:
            msg = f"Could not find a place called '{city}'. Please specify the city name again."
            _log(msg, player)
            return msg
        msg = build_report(place, fetch(place["latitude"], place["longitude"]), when)
    except Exception as e:
        print(f"[Weather] live data unavailable: {type(e).__name__}: {e}")
        url = f"https://www.google.com/search?q={quote_plus(f'weather in {city} {when}')}"
        opened = False
        try:
            opened = bool(webbrowser.open(url))
        except Exception:
            pass
        msg = (f"Could not get live weather data for {city} (the weather service did not answer). "
               + ("I opened a weather page in the browser instead." if opened else "I could not open a weather page either."))
        _log(msg, player)
        return msg

    _log(msg, player)
    if session_memory:
        try:
            session_memory.set_last_search(query=f"weather in {city} {when}", response=msg)
        except Exception:
            pass
    return msg


def _log(message: str, player=None) -> None:
    print(f"[Weather] {message}")
    if player:
        try:
            player.write_log(f"JARVIS: {message}")
        except Exception:
            pass


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "weather_report",
    "description": "Returns the real current weather and a 3-day forecast for a city (temperature, conditions, rain chance, wind) as text to tell the user.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "city": {
                "type": "STRING",
                "description": "City name"
            },
            "time": {
                "type": "STRING",
                "description": "today (default) | tomorrow | day after tomorrow"
            }
        },
        "required": [
            "city"
        ]
    },
    "handler": weather_action,
}

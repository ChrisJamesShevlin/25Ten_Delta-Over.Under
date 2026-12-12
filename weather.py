"""Weather at the stadium, from Open-Meteo (free, no key). Sends only the town name / coordinates.

suggest() maps the numbers onto the Weather read. Thresholds are rules of thumb,
not measured: the suggestion fills the dropdown, you can override it.
"""
from datetime import datetime

import requests

_geo_cache = {}

HEAVY_RAIN_24H_MM = 15.0   # lots of rain in the last day: pitch likely heavy
WET_RAIN_3H_MM = 1.0       # raining now or recently: wet, slippery
WINDY_KMH = 35.0           # sustained wind
GUSTY_KMH = 55.0           # gusts
HOT_C = 25.0


def geocode(town):
    if town in _geo_cache:
        return _geo_cache[town]
    r = requests.get("https://geocoding-api.open-meteo.com/v1/search",
                     params={"name": town, "count": 1, "countryCode": "GB"}, timeout=15)
    res = (r.json().get("results") or [None])[0]
    _geo_cache[town] = (res["latitude"], res["longitude"], res.get("admin1", "")) if res else None
    return _geo_cache[town]


def current(lat, lon):
    r = requests.get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": lat, "longitude": lon, "timezone": "Europe/London",
        "current": "temperature_2m,precipitation,wind_speed_10m,wind_gusts_10m",
        "hourly": "precipitation", "past_days": 1, "forecast_days": 1}, timeout=15)
    d = r.json()
    cur = d["current"]
    now = cur["time"][:13]
    times, rain = d["hourly"]["time"], d["hourly"]["precipitation"]
    upto = [i for i, t in enumerate(times) if t[:13] <= now]
    last = upto[-1] if upto else len(times) - 1
    rain24 = sum(x or 0 for x in rain[max(0, last - 23): last + 1])
    rain3 = sum(x or 0 for x in rain[max(0, last - 2): last + 1])
    return {"temp_c": cur["temperature_2m"], "rain_now_mm": cur["precipitation"], "rain_3h_mm": round(rain3, 1),
            "rain_24h_mm": round(rain24, 1), "wind_kmh": cur["wind_speed_10m"], "gust_kmh": cur["wind_gusts_10m"]}


def suggest(w):
    """(weather option key, reason) for the Weather read."""
    if w["rain_24h_mm"] >= HEAVY_RAIN_24H_MM:
        return "heavy", f'{w["rain_24h_mm"]}mm rain in 24h'
    if w["rain_3h_mm"] >= WET_RAIN_3H_MM or w["rain_now_mm"] > 0.2:
        return "wet", f'{w["rain_3h_mm"]}mm rain in 3h'
    if w["wind_kmh"] >= WINDY_KMH or w["gust_kmh"] >= GUSTY_KMH:
        return "wind", f'wind {w["wind_kmh"]:.0f} km/h, gusts {w["gust_kmh"]:.0f}'
    if w["temp_c"] >= HOT_C:
        return "hot", f'{w["temp_c"]:.0f}°C'
    return "normal", "dry, light wind"


def for_venue(venue_town):
    g = geocode(venue_town)
    if not g:
        return None
    w = current(g[0], g[1])
    key, why = suggest(w)
    return {**w, "town": venue_town, "suggest": key, "why": why,
            "at": datetime.now().strftime("%H:%M")}


if __name__ == "__main__":
    import sys
    print(for_venue(sys.argv[1] if len(sys.argv) > 1 else "Preston"))

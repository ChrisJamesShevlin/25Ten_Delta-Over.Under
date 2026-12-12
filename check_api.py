"""One-off check of what the API-Football free plan returns. Prints no secrets.

Run:  python3 check_api.py
Reads API_FOOTBALL_KEY from .env in this folder. Uses about 4-6 requests.
"""
import json
import sys
from pathlib import Path

import requests

env = Path(__file__).parent / ".env"
key = None
if env.exists():
    for line in env.read_text().splitlines():
        if line.startswith("API_FOOTBALL_KEY="):
            key = line.split("=", 1)[1].strip()
if not key or key == "put-your-key-here":
    sys.exit("No key: add API_FOOTBALL_KEY=... to .env first")

BASE = "https://v3.football.api-sports.io"
H = {"x-apisports-key": key}


def get(path, **params):
    r = requests.get(f"{BASE}/{path}", headers=H, params=params, timeout=30)
    r.raise_for_status()
    d = r.json()
    if d.get("errors"):
        print("  API errors:", d["errors"])
    return d


st = get("status")["response"]
print("plan:", st.get("subscription", {}).get("plan"), "| requests today:",
      st.get("requests", {}).get("current"), "/", st.get("requests", {}).get("limit_day"))

# English leagues: 39 Premier League, 40 Championship, 41 League One, 42 League Two
for lid in (39, 40, 41, 42):
    lg = get("leagues", id=lid)["response"]
    if not lg:
        print(lid, "not found"); continue
    seasons = lg[0]["seasons"]
    cur = [s for s in seasons if s.get("current")] or seasons[-1:]
    cov = cur[0].get("coverage", {}).get("fixtures", {})
    print(f'{lg[0]["league"]["name"]:16} season {cur[0]["year"]}: statistics={cov.get("statistics_fixtures")} events={cov.get("events")} lineups={cov.get("lineups")}')

# One finished League Two fixture: what statistics come back?
fx = get("fixtures", league=42, season=cur[0]["year"], last=1)["response"]
if fx:
    f = fx[0]
    print("sample fixture:", f["teams"]["home"]["name"], "v", f["teams"]["away"]["name"], f["fixture"]["date"][:10])
    stats = get("fixtures/statistics", fixture=f["fixture"]["id"], half="true")["response"]
    if stats:
        print("stat types:", [s["type"] for s in stats[0]["statistics"]])
        print("has xG:", any("expected" in s["type"].lower() for s in stats[0]["statistics"]))
        print("per-half split returned:", "statistics_1h" in json.dumps(stats))
    else:
        print("no statistics returned for this fixture")

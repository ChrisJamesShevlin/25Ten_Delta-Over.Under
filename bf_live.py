"""Read-only Betfair prices for the HT app.

Reuses the snooker project's betfair_api login (credentials stay in that
project's gitignored .env, never read here). This module itself only calls
listMarketCatalogue and listMarketBook; order placement lives in orders.py.
"""
import importlib.util
import re
import sys
from datetime import datetime, timedelta, timezone

# Load ONLY betfair_api.py from the snooker project, by file path. Adding the
# snooker folder to sys.path would let its app.py / model.py shadow ours.
_spec = importlib.util.spec_from_file_location(
    "betfair_api", "/home/chris/Documents/Python_Projects/Snooker/betfair_api.py")
betfair_api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(betfair_api)

MARKETS = {"OVER_UNDER_15": "Over 1.5 Goals", "OVER_UNDER_25": "Over 2.5 Goals"}


def _key(name):
    return re.sub(r"[^a-z]", "", name.lower())[:5]


def find_markets(home, away):
    """{'OVER_UNDER_15': (market_id, selection_id), 'OVER_UNDER_25': ...} for the match, or {}."""
    now = datetime.now(timezone.utc)
    cat = betfair_api.list_market_catalogue(
        {"eventTypeIds": ["1"], "marketCountries": ["GB"],
         "marketTypeCodes": list(MARKETS),
         "marketStartTime": {"from": (now - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "to": (now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")}},
        ["EVENT", "RUNNER_DESCRIPTION", "MARKET_DESCRIPTION"], max_results=500)
    want = (_key(home), _key(away))
    out = {}
    for m in cat:
        ev = m.get("event", {}).get("name", "")
        if " v " not in ev:
            continue
        h, a = ev.split(" v ", 1)
        if (_key(h), _key(a)) != want:
            continue
        mtype = m.get("description", {}).get("marketType")
        sel = next((r["selectionId"] for r in m.get("runners", []) if r.get("runnerName") == MARKETS.get(mtype)), None)
        if mtype in MARKETS and sel:
            out[mtype] = (m["marketId"], sel)
    return out


def prices(markets):
    """{'OVER_UNDER_15': {back, lay, ltp, matched, inplay, status}, ...}"""
    if not markets:
        return {}
    ids = {mid: (mtype, sel) for mtype, (mid, sel) in markets.items()}
    books = betfair_api.list_market_book(list(ids), ["EX_BEST_OFFERS"])
    out = {}
    for b in books:
        mtype, sel = ids[b["marketId"]]
        r = next((x for x in b.get("runners", []) if x["selectionId"] == sel), {})
        ex = r.get("ex", {})
        back = ex.get("availableToBack") or []
        lay = ex.get("availableToLay") or []
        out[mtype] = {
            "back": back[0]["price"] if back else None,
            "back_size": round(back[0]["size"]) if back else None,
            "lay": lay[0]["price"] if lay else None,
            "ltp": r.get("lastPriceTraded"),
            "matched": round(b.get("totalMatched") or 0),
            "inplay": b.get("inplay"),
            "status": b.get("status"),
        }
    return out


if __name__ == "__main__":
    import json
    mk = find_markets(sys.argv[1], sys.argv[2])
    print(mk)
    print(json.dumps(prices(mk), indent=1))

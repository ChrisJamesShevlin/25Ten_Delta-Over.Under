"""Read-only Betfair prices for the HT app.

Reuses the snooker project's betfair_api login (credentials stay in that
project's gitignored .env, never read here). This module itself only calls
listMarketCatalogue and listMarketBook; order placement lives in orders.py.
"""
import importlib.util
import difflib
import re
import os
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone

# Load ONLY betfair_api.py from the snooker project, by file path. Adding the
# snooker folder to sys.path would let its app.py / model.py shadow ours.
# Path comes from BETFAIR_API_PATH, else the sibling Snooker folder (../Snooker/betfair_api.py).
_BF_PATH = os.environ.get("BETFAIR_API_PATH") or str(Path(__file__).resolve().parent.parent / "Snooker" / "betfair_api.py")
_spec = importlib.util.spec_from_file_location("betfair_api", _BF_PATH)
betfair_api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(betfair_api)

MARKETS = {"OVER_UNDER_15": "Over 1.5 Goals", "OVER_UNDER_25": "Over 2.5 Goals", "OVER_UNDER_35": "Over 3.5 Goals",
           "OVER_UNDER_45": "Over 4.5 Goals", "OVER_UNDER_55": "Over 5.5 Goals", "OVER_UNDER_65": "Over 6.5 Goals",
           "OVER_UNDER_75": "Over 7.5 Goals"}


def market_key(line):
    """2.5 -> 'OVER_UNDER_25'."""
    return f"OVER_UNDER_{int(round(line * 10))}"


def _key(name):
    return re.sub(r"[^a-z]", "", name.lower())[:5]


# Betfair abbreviates club names; Flashscore usually spells them out
_ALIASES = [(r"\bman city\b", "manchester city"), (r"\bman utd\b", "manchester united"), (r"\bman united\b", "manchester united"),
            (r"\bnottm\b|\bnott'm\b", "nottingham"), (r"\bsheff\b", "sheffield"), (r"\bwolves\b", "wolverhampton"),
            (r"\bspurs\b", "tottenham"), (r"\bqpr\b", "queens park rangers"), (r"\bwest brom\b", "west bromwich"),
            (r"\bmk dons\b", "milton keynes dons"), (r"\butd\b", "united"), (r"\bwed\b", "wednesday"),
            (r"\bbrighton\b", "brighton hove albion"), (r"\bnewport co\b", "newport county"), (r"\bafc\b", ""), (r"\bfc\b", "")]


def _norm(name):
    n = name.lower().replace("&", "and")
    for pat, rep in _ALIASES:
        n = re.sub(pat, rep, n)
    return re.sub(r"[^a-z]", "", n)


def _sim(a, b):
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a.startswith(b) or b.startswith(a):
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def find_markets(home, away):
    """{'OVER_UNDER_15': (market_id, selection_id), 'OVER_UNDER_25': ...} for the match, or {}."""
    now = datetime.now(timezone.utc)
    cat = betfair_api.list_market_catalogue(
        {"eventTypeIds": ["1"], "marketCountries": ["GB"],
         "marketTypeCodes": list(MARKETS),
         "marketStartTime": {"from": (now - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "to": (now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")}},
        ["EVENT", "RUNNER_DESCRIPTION", "MARKET_DESCRIPTION"], max_results=500)
    # best-matching event: both sides must look alike (handles Man City / Manchester City etc.)
    scores = {}
    for m in cat:
        ev = m.get("event", {}).get("name", "")
        if " v " in ev and ev not in scores:
            h, a = ev.split(" v ", 1)
            sh, sa = _sim(h, home), _sim(a, away)
            scores[ev] = sh + sa if min(sh, sa) >= 0.6 else 0
    best = max(scores, key=scores.get, default=None)
    if not best or scores[best] < 1.4:
        return {}
    out = {}
    for m in cat:
        if m.get("event", {}).get("name") != best:
            continue
        mtype = m.get("description", {}).get("marketType")
        if mtype not in MARKETS:
            continue
        runners = {r.get("runnerName"): r["selectionId"] for r in m.get("runners", [])}
        over, under = runners.get(MARKETS[mtype]), runners.get(MARKETS[mtype].replace("Over", "Under"))
        if over:
            out[mtype] = (m["marketId"], over)
        if under:
            out[mtype + "_U"] = (m["marketId"], under)   # the Under runner of the same market
    return out


def prices(markets):
    """{'OVER_UNDER_15': {back, lay, ltp, matched, inplay, status}, 'OVER_UNDER_15_U': {...Under runner}, ...}"""
    if not markets:
        return {}
    ids = {}   # market id -> [(key, selection id)]: Over and Under runners share one market
    for key, (mid, sel) in markets.items():
        ids.setdefault(mid, []).append((key, sel))
    books = betfair_api.list_market_book(list(ids), ["EX_BEST_OFFERS"])
    out = {}
    for b in books:
        for key, sel in ids[b["marketId"]]:
            r = next((x for x in b.get("runners", []) if x["selectionId"] == sel), {})
            ex = r.get("ex", {})
            back = ex.get("availableToBack") or []
            lay = ex.get("availableToLay") or []
            out[key] = {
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

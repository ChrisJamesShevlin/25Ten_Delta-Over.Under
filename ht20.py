"""2-0 half-time Under bot (side project, mechanical, no reads).

Rule (backtest 2026-12-13, 4 seasons E0-E3, n=196, Under ROI +26% +/-7.9, positive every season and league):
  at HALF-TIME with the score 2-0 (either way), if the Over 3.5 best back is below over_max (2.00),
  back UNDER 3.5.

Order logic (same idea as the snooker bot):
  * during the break, offer one tick inside the spread (just under the best Under lay) and step down
    toward the best back over ramp_seconds; never below under_min
  * when the 2nd half starts and we are still unmatched: take the best back if it is still >= under_min,
    else cancel
  * cancel on any goal, past minute cancel_minute of the 2nd half, or if the market closes
  * one order per match, flat stake, a daily cap, every step logged

Runs as a background thread inside app.py. Config: config.json "ht20".
"""
import csv
import re
import threading
import time
import traceback
from datetime import datetime, date
from pathlib import Path

import bf_live
import fs_live
import model
from bf_live import betfair_api

CFG = model.CONFIG["ht20"]
LOGS = Path(__file__).parent / "logs"
LOGS.mkdir(exist_ok=True)
EVENTS = LOGS / "ht20_events.csv"     # every step
BETS = LOGS / "ht20_bets.csv"         # one row per 2-0 spot (bet or skip), with the result
EVENT_FIELDS = ["time", "mid", "match", "event", "price", "best_back", "best_lay", "over_back", "matched", "bet_id", "note"]
BET_FIELDS = ["date", "mid", "league", "match", "ht_score", "decision", "over_back", "under_back", "under_lay", "status",
              "price", "matched", "avg_price", "bet_id", "ft_score", "result", "pnl", "note"]
MKT = "OVER_UNDER_35"
WORKING = ("offering", "taking", "starting")

STATE = {"running": False, "mode": "", "last_poll": None, "next_poll": None, "error": "", "matches": [],
         "balance": None, "today_bets": 0}
BETS_BY_MID = {}           # mid -> bet row dict (persisted to BETS)
_lock = threading.Lock()


# ---------------------------------------------------------------- persistence
def _event(row):
    new = not EVENTS.exists()
    with EVENTS.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=EVENT_FIELDS)
        if new:
            w.writeheader()
        w.writerow({**{k: row.get(k, "") for k in EVENT_FIELDS}, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})


def _save_bets():
    with _lock:
        rows = list(BETS_BY_MID.values())
    tmp = BETS.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=BET_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in BET_FIELDS})
    tmp.replace(BETS)


def _load_bets():
    if BETS.exists():
        with BETS.open() as f:
            for r in csv.DictReader(f):
                BETS_BY_MID[r["mid"]] = r


def bets():
    with _lock:
        out = [dict(r) for r in BETS_BY_MID.values()]
    for r in out:
        lv = LIVE.get(r["mid"])
        if lv:
            r.update(live_score=lv.get("score"), live_status=lv.get("status"), live_phase=lv.get("phase"))
    return out


# ---------------------------------------------------------------- helpers
def _goals(score):
    m = re.fullmatch(r"(\d+)-(\d+)", score or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _is_20(score):
    g = _goals(score)
    return bool(g) and sorted(g) == [0, 2]


def _phase(status):
    s = (status or "").strip().lower()
    if "half" in s and "time" in s or s == "ht":
        return "half_time"
    if re.search(r"finish|after|ft|awarded", s):
        return "finished"
    if re.search(r"postpon|cancel|abandon|interrupt", s):
        return "off"
    m = re.match(r"(\d+)", s)
    if m and not re.search(r":", s):
        return "live"
    return "not_started"


def _minute(status):
    m = re.match(r"(\d+)", (status or "").strip())
    return int(m.group(1)) if m else None


def _bet_id(resp):
    rep = (resp.get("instructionReports") or [{}])[0]
    return rep.get("betId") or (rep.get("placeInstructionReport") or {}).get("betId")


def _order_state(market_id, bet_id):
    resp = betfair_api.list_current_orders(market_ids=[market_id], bet_ids=[bet_id])
    for o in resp.get("currentOrders", []):
        if o.get("betId") == bet_id:
            return (o.get("sizeMatched") or 0.0, o.get("sizeRemaining") or 0.0, True, o.get("averagePriceMatched") or 0.0)
    return 0.0, 0.0, False, 0.0


def _target(bb, bl, floor, frac):
    """From one tick under the best lay down to the best back, never below floor."""
    floor = betfair_api.round_to_tick(floor, "up")
    if not bb:
        return floor
    if not bl:
        return max(bb, floor)
    hi = betfair_api.tick_down(bl) if betfair_api.tick_down(bl) > bb else bl
    lo = max(bb, floor)
    if hi <= lo:
        return lo
    return max(betfair_api.round_to_tick(hi - frac * (hi - lo), "up"), lo)


def _ticks_apart(bb, bl):
    if not bb or not bl or bl <= bb:
        return 0
    n, p = 0, bl
    while p > bb and n < 50:
        p = betfair_api.tick_down(p)
        n += 1
    return n


def _book(markets):
    """Over and Under best prices plus the Under runner's 3-level ladder (for the dashboard card)."""
    mkid, over_sel = markets[MKT]
    _, under_sel = markets[MKT + "_U"]
    b = (betfair_api.list_market_book([mkid], ["EX_BEST_OFFERS"]) or [{}])[0]
    out = {"total": round(b.get("totalMatched") or 0), "status": b.get("status")}
    for key, sel in ((MKT, over_sel), (MKT + "_U", under_sel)):
        r = next((x for x in b.get("runners", []) if x["selectionId"] == sel), {})
        ex = r.get("ex", {})
        backs = [(o["price"], round(o["size"])) for o in (ex.get("availableToBack") or [])][:3]
        lays = [(o["price"], round(o["size"])) for o in (ex.get("availableToLay") or [])][:3]
        out[key] = {"back": backs[0][0] if backs else None, "lay": lays[0][0] if lays else None,
                    "status": b.get("status"), "ltp": r.get("lastPriceTraded"), "backs": backs, "lays": lays}
    return out


def _today_count():
    today = date.today().isoformat()
    return sum(1 for r in BETS_BY_MID.values() if r.get("date") == today and r.get("decision") == "BET")


# ---------------------------------------------------------------- the order worker (one thread per spot)
LIVE = {}     # mid -> {"phase", "status", "score"} from the latest scan, read by the worker


def _worker(row, markets):
    mid, name = row["mid"], row["match"]
    market_id, sel = markets[MKT + "_U"]
    stake, floor, dry = float(CFG["stake"]), float(CFG["under_min"]), CFG["dry_run"]
    bet_id, price, t0 = None, None, time.time()
    prior = {"m": 0.0, "v": 0.0}
    ht_score = row["ht_score"]

    def upd(**kw):
        with _lock:
            row.update(kw)
        _save_bets()

    def record(m, avg):
        tot = prior["m"] + m
        upd(matched=round(tot, 2), avg_price=round((prior["v"] + m * avg) / tot, 2) if tot > 0 else "")

    def stop(status, note):
        nonlocal bet_id
        if bet_id and not dry:
            try:
                betfair_api.cancel_order(market_id, bet_id)
            except Exception as e:
                note += f" (cancel error: {e})"
            m, _, _, avg = _order_state(market_id, bet_id)
            record(m, avg)
        matched = float(row.get("matched") or 0)
        final = status if matched == 0 else ("matched" if matched >= stake - 0.01 else "part-matched, rest cancelled")
        upd(status=final, note=note)
        _event({"mid": mid, "match": name, "event": final, "price": price, "bet_id": bet_id, "matched": matched, "note": note})

    try:
        while True:
            lv = LIVE.get(mid, {})
            phase, score, status = lv.get("phase"), lv.get("score"), lv.get("status")
            if row.get("cancel_requested"):
                return stop("cancelled", "cancelled from the dashboard")
            if score and score != ht_score:
                return stop("cancelled", f"goal: {ht_score} -> {score}")
            if phase == "finished":
                return stop("cancelled", "match finished")
            second_half = phase == "live"
            m2 = (_minute(status) or 45) - 45 if second_half else None
            if second_half and m2 is not None and m2 > CFG["cancel_minute"]:
                return stop("cancelled", f"past minute {CFG['cancel_minute']} of the 2nd half")

            px = _book(markets)
            un, ov = px.get(MKT + "_U") or {}, px.get(MKT) or {}
            if un.get("status") and un["status"] != "OPEN":
                if un["status"] == "CLOSED":
                    return stop("cancelled", "market closed")
                time.sleep(3)          # suspended (goal check / VAR): wait, Betfair lapses unmatched on a goal
                continue
            bb, bl = un.get("back"), un.get("lay")
            frac = 1.0 if second_half else min(1.0, (time.time() - t0) / CFG["ramp_seconds"])
            new_price = _target(bb, bl, floor, frac)
            if second_half and (not bb or bb < floor):
                return stop("cancelled", f"2nd half started, best back {bb} below our minimum {floor}")
            with _lock:
                row.update(best_back=bb, best_lay=bl, over_now=ov.get("back"), backs=un.get("backs"), lays=un.get("lays"),
                           ltp=un.get("ltp"), total_matched=px.get("total"), spread=_ticks_apart(bb, bl),
                           live_score=score, live_status=status, live_phase=phase, ramp=round(frac, 2),
                           updated=datetime.now().strftime("%H:%M:%S"))

            if dry:
                if price and bb and bb >= price:
                    upd(status="matched", matched=stake, avg_price=price, note="dry run: best back reached our price")
                    _event({"mid": mid, "match": name, "event": "matched (dry)", "price": price})
                    return
                if new_price != price:
                    price = new_price
                    upd(status="taking" if frac >= 1 else "offering", price=price)
                    _event({"mid": mid, "match": name, "event": "would post", "price": price, "best_back": bb, "best_lay": bl})
            else:
                if bet_id is None:
                    resp = betfair_api.place_limit_order(market_id, sel, "BACK", new_price, stake, "LAPSE")
                    bet_id = _bet_id(resp)
                    if not bet_id:
                        upd(status="error", note=f"placement failed: {str(resp)[:150]}")
                        _event({"mid": mid, "match": name, "event": "error", "note": str(resp)[:200]})
                        return
                    price = new_price
                    upd(status="taking" if frac >= 1 else "offering", price=price, bet_id=bet_id)
                    _event({"mid": mid, "match": name, "event": "posted", "price": price, "best_back": bb,
                            "best_lay": bl, "over_back": ov.get("back"), "bet_id": bet_id})
                else:
                    m, remaining, found, avg = _order_state(market_id, bet_id)
                    record(m, avg)
                    if float(row["matched"] or 0) >= stake - 0.01:
                        upd(status="matched", note=f"fully matched at {row['avg_price']}")
                        _event({"mid": mid, "match": name, "event": "matched", "price": row["avg_price"], "bet_id": bet_id})
                        return
                    if not found or remaining <= 0:
                        st = "matched" if float(row["matched"] or 0) > 0 else "lapsed"
                        upd(status=st, note="order gone from the book (fill or lapse on suspension)")
                        _event({"mid": mid, "match": name, "event": st, "bet_id": bet_id})
                        return
                    if new_price != price:
                        resp = betfair_api.replace_order(market_id, bet_id, new_price)
                        nid = _bet_id(resp)
                        if nid:
                            prior["m"] += m
                            prior["v"] += m * avg
                            bet_id, price = nid, new_price
                            upd(price=price, bet_id=bet_id, status="taking" if frac >= 1 else "offering")
                            _event({"mid": mid, "match": name, "event": "repriced", "price": price,
                                    "best_back": bb, "best_lay": bl, "bet_id": bet_id, "matched": m})
            time.sleep(CFG["reprice_seconds"])
    except Exception as e:
        note = f"{type(e).__name__}: {e}"[:200]
        if bet_id and not dry:
            try:
                betfair_api.cancel_order(market_id, bet_id)
                note += " (order cancelled)"
            except Exception:
                note += " (CANCEL FAILED: check Betfair now)"
        upd(status="error", note=note)
        _event({"mid": mid, "match": name, "event": "error", "note": note})


# ---------------------------------------------------------------- spotting 2-0 half-times
def _consider(m):
    """A match is 2-0 at half-time: decide, and start the worker if it qualifies."""
    mid = m["mid"]
    if mid in BETS_BY_MID:
        return
    name = f'{m["home"]} v {m["away"]}'
    row = {"date": date.today().isoformat(), "mid": mid, "league": m["league"], "match": name,
           "ht_score": m["score"], "decision": "", "status": "", "matched": 0, "note": ""}
    with _lock:
        BETS_BY_MID[mid] = row

    def skip(note, **kw):
        row.update(decision="SKIP", status="skipped", note=note, **kw)
        _save_bets()
        _event({"mid": mid, "match": name, "event": "skip", "note": note})

    markets = bf_live.find_markets(m["home"], m["away"])
    if MKT not in markets or MKT + "_U" not in markets:
        return skip("no Betfair Over/Under 3.5 market found")
    px = bf_live.prices({k: markets[k] for k in (MKT, MKT + "_U")})
    ov, un = px.get(MKT) or {}, px.get(MKT + "_U") or {}
    kw = dict(over_back=ov.get("back") or "", under_back=un.get("back") or "", under_lay=un.get("lay") or "")
    if not ov.get("back"):
        return skip("no Over 3.5 back price", **kw)
    if ov["back"] >= CFG["over_max"]:
        return skip(f"Over 3.5 at {ov['back']:.2f}: the market is not expecting goals (rule needs < {CFG['over_max']:.2f})", **kw)
    if _today_count() >= CFG["max_bets_per_day"]:
        return skip(f"daily cap of {CFG['max_bets_per_day']} bets reached", **kw)
    if not CFG["dry_run"]:
        bal = float(betfair_api.get_account_funds().get("availableToBetBalance") or 0)
        STATE["balance"] = bal
        if bal < CFG["stake"]:
            return skip(f"balance £{bal:.2f} below the £{CFG['stake']:.2f} stake", **kw)
    row.update(decision="BET", status="starting", stake=CFG["stake"], **kw)
    _save_bets()
    _event({"mid": mid, "match": name, "event": "spot", "over_back": ov.get("back"), "best_back": un.get("back"),
            "best_lay": un.get("lay")})
    threading.Thread(target=_worker, args=(row, {k: markets[k] for k in (MKT, MKT + "_U")}), daemon=True).start()


def _settle(m):
    """Finished match: fill in the result and P&L for any spot on it."""
    r = BETS_BY_MID.get(m["mid"])
    if not r or r.get("result") or not _goals(m["score"]):
        return
    ht, ft = _goals(r["ht_score"]), _goals(m["score"])
    more = sum(ft) - sum(ht)
    won = more <= 1           # Under 3.5 at 2-0 wins with 0 or 1 more goal
    matched, avg = float(r.get("matched") or 0), float(r.get("avg_price") or 0)
    pnl = (matched * (avg - 1) * (1 - model.COMMISSION) if won else -matched) if matched else 0.0
    with _lock:
        r.update(ft_score=m["score"], result="WON" if won else "LOST", pnl=round(pnl, 2))
    _save_bets()


def _recover():
    """On start-up: no order is left unwatched. Anything still working from a previous run is cancelled."""
    for r in BETS_BY_MID.values():
        if r.get("status") in WORKING and r.get("bet_id") and not CFG["dry_run"]:
            try:
                cat = bf_live.find_markets(*r["match"].split(" v ", 1))
                if MKT + "_U" in cat:
                    mkid = cat[MKT + "_U"][0]
                    betfair_api.cancel_order(mkid, r["bet_id"])
                    m, _, _, avg = _order_state(mkid, r["bet_id"])
                    r.update(matched=m, avg_price=avg or "")
                r.update(status="matched" if float(r.get("matched") or 0) > 0 else "cancelled",
                         note="app restarted: unmatched part cancelled")
            except Exception as e:
                r.update(status="error", note=f"restart cleanup failed, CHECK BETFAIR: {e}"[:200])
        elif r.get("status") in WORKING:
            r.update(status="cancelled", note="app restarted")
    _save_bets()


def _loop():
    _load_bets()
    _recover()
    STATE.update(running=True, mode="DRY RUN" if CFG["dry_run"] else "LIVE")
    while True:
        wait = CFG["poll_idle_seconds"]
        try:
            ms = fs_live.list_matches()
            for m in ms:
                m["phase"] = _phase(m["status"])
                LIVE[m["mid"]] = {"phase": m["phase"], "status": m["status"], "score": m["score"]}
            STATE.update(matches=ms, last_poll=datetime.now().strftime("%H:%M:%S"), error="")
            for m in ms:
                if m["phase"] == "half_time" and _is_20(m["score"]):
                    try:
                        _consider(m)
                    except Exception as e:
                        STATE["error"] = f"{m['home']} v {m['away']}: {type(e).__name__}: {e}"[:200]
                if m["phase"] == "finished":
                    _settle(m)
            # results for spots from earlier days (not on today's list): one match page per poll
            old = [r for r in BETS_BY_MID.values() if not r.get("result") and r.get("date", "") < date.today().isoformat()]
            if old:
                st = fs_live.match_state(old[0]["mid"])
                if st.get("phase") == "finished":
                    _settle({"mid": old[0]["mid"], "score": st["score"]})
            if not CFG["dry_run"]:
                try:
                    STATE["balance"] = float(betfair_api.get_account_funds().get("availableToBetBalance") or 0)
                except Exception:
                    pass
            busy = any(r.get("status") in WORKING for r in BETS_BY_MID.values())
            near = any(m["phase"] == "half_time" or (m["phase"] == "live" and (_minute(m["status"]) or 0) >= 30)
                       for m in ms)
            live = any(m["phase"] == "live" for m in ms)
            wait = CFG["poll_fast_seconds"] if (busy or near) else (CFG["poll_live_seconds"] if live else CFG["poll_idle_seconds"])
            STATE["today_bets"] = _today_count()
        except Exception as e:
            STATE["error"] = f"{type(e).__name__}: {e}"[:200]
            traceback.print_exc()
            wait = 60
        STATE["next_poll"] = datetime.fromtimestamp(time.time() + wait).strftime("%H:%M:%S")
        time.sleep(wait)


# ---------------------------------------------------------------- today's fixtures: live Over 3.5 chance (the bot's market)
O25 = {}          # mid -> {"market": (market_id, over_sel), "p": chance 0-1, "back", "lay", "status"}
_o25_cat = {"t": 0}


def _o25_map(ms):
    """Match today's Flashscore fixtures to Betfair Over/Under 3.5 markets with ONE catalogue call."""
    from datetime import timedelta, timezone
    need = [m for m in ms if m["mid"] not in O25]
    if not need and time.time() - _o25_cat["t"] < 1800:
        return
    now = datetime.now(timezone.utc)
    cat = betfair_api.list_market_catalogue(
        {"eventTypeIds": ["1"], "marketCountries": ["GB"], "marketTypeCodes": ["OVER_UNDER_35"],
         "marketStartTime": {"from": (now - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "to": (now + timedelta(hours=14)).strftime("%Y-%m-%dT%H:%M:%SZ")}},
        ["EVENT", "RUNNER_DESCRIPTION"], max_results=500)
    _o25_cat["t"] = time.time()
    for m in need:
        best, sc = None, 0
        for c in cat:
            ev = c.get("event", {}).get("name", "")
            if " v " not in ev:
                continue
            h, a = ev.split(" v ", 1)
            sh, sa = bf_live._sim(h, m["home"]), bf_live._sim(a, m["away"])
            if min(sh, sa) >= 0.6 and sh + sa > sc:
                best, sc = c, sh + sa
        if best and sc >= 1.4:
            sel = next((r["selectionId"] for r in best.get("runners", []) if r.get("runnerName") == "Over 3.5 Goals"), None)
            if sel:
                O25[m["mid"]] = {"market": (best["marketId"], sel), "p": None}


def _o25_prices():
    live = {mid: o for mid, o in O25.items() if o.get("status") != "CLOSED"}
    if not live:
        return
    ids = list({o["market"][0] for o in live.values()})
    for i in range(0, len(ids), 40):
        for b in betfair_api.list_market_book(ids[i:i + 40], ["EX_BEST_OFFERS"]):
            for o in live.values():
                if o["market"][0] != b["marketId"]:
                    continue
                r = next((x for x in b.get("runners", []) if x["selectionId"] == o["market"][1]), {})
                ex = r.get("ex", {})
                bk = (ex.get("availableToBack") or [{}])[0].get("price")
                ly = (ex.get("availableToLay") or [{}])[0].get("price")
                ltp = r.get("lastPriceTraded")
                p = (1 / bk + 1 / ly) / 2 if bk and ly and ly / bk < 1.5 else (1 / ltp if ltp else None)
                o.update(back=bk, lay=ly, status=b.get("status"), inplay=b.get("inplay"))
                if p is not None:
                    o["p"] = round(p, 3)


def _o25_loop():
    while True:
        try:
            ms = [m for m in STATE["matches"] if m.get("phase") in ("live", "half_time", "not_started")]
            if ms:
                _o25_map(ms)
                _o25_prices()
        except Exception as e:
            STATE["o25_error"] = f"{type(e).__name__}: {e}"[:200]
        ms_all = STATE["matches"]
        time.sleep(10 if not ms_all else (30 if any(m.get("phase") in ("live", "half_time") for m in ms_all) else 300))


def fixtures():
    out = []
    for m in STATE["matches"]:
        g = _goals(m["score"])
        o = O25.get(m["mid"], {})
        out.append({**m, "goals": sum(g) if g else None, "o25_p": o.get("p"), "o25_back": o.get("back"),
                    "o25_lay": o.get("lay")})
    return out


def start():
    if CFG.get("enabled"):
        threading.Thread(target=_loop, daemon=True).start()
        threading.Thread(target=_o25_loop, daemon=True).start()


def cancel(mid):
    r = BETS_BY_MID.get(mid)
    if r:
        r["cancel_requested"] = True

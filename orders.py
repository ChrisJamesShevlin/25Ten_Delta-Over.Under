"""Order worker for the HT app: backs Over 1.5 with a resting offer, snooker-bot style.

Rules (agreed 2026-12-12):
  * post one tick inside the spread (just below best lay) and let a layer come to us
  * step down toward the best back price over the ramp, reaching it by
    minute RAMP_END of the 2nd half or ramp_seconds after the click, whichever is first
  * never below our minimum price, recomputed every step for the current minute
  * cancel anything unmatched after minute cancel_minute of the 2nd half;
    persistence LAPSE also lets Betfair cancel on a goal / red-card suspension
  * one order per match, flat stake from config, every step logged

DRY RUN is the default (config orders.dry_run): nothing is sent to Betfair, the
worker logs what it would post and treats the order as filled once the best
back price reaches our price.
"""
import csv
import threading
import time
from datetime import datetime
from pathlib import Path

import bf_live
import model
from bf_live import betfair_api

LOG = Path(__file__).parent / "logs" / "orders_log.csv"   # private logs repo
LOG_FIELDS = ["time", "mid", "match", "mode", "side", "event", "price", "best_back", "best_lay",
              "min_price", "minute_2h", "stake", "matched", "bet_id", "note"]
OCFG = model.CONFIG["orders"]
ORDERS = {}          # mid -> status dict (shown in the app)
_lock = threading.Lock()


def _log(row):
    new = not LOG.exists()
    with LOG.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if new:
            w.writeheader()
        row = {**row, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        w.writerow({k: row.get(k, "") for k in LOG_FIELDS})


def _bet_id(resp):
    rep = (resp.get("instructionReports") or [{}])[0]
    return rep.get("betId") or (rep.get("placeInstructionReport") or {}).get("betId")


def _order_state(market_id, bet_id):
    """(matched, remaining, found, average matched price) for one live order."""
    resp = betfair_api.list_current_orders(market_ids=[market_id], bet_ids=[bet_id])
    for o in resp.get("currentOrders", []):
        if o.get("betId") == bet_id:
            return (o.get("sizeMatched") or 0.0, o.get("sizeRemaining") or 0.0, True,
                    o.get("averagePriceMatched") or 0.0)
    return 0.0, 0.0, False, 0.0


def target(best_back, best_lay, floor, frac):
    """Back-order price: from one tick under best lay down toward best back, never below floor.

    frac 0 = start of ramp, 1 = end of ramp (at best back, i.e. a take if it is >= floor)."""
    floor = betfair_api.round_to_tick(floor, "up")
    if not best_back or not best_lay:
        return floor
    hi = betfair_api.tick_down(best_lay) if betfair_api.tick_down(best_lay) > best_back else best_lay
    lo = max(best_back, floor)
    if hi <= lo:
        return lo
    return max(betfair_api.round_to_tick(hi - frac * (hi - lo), "up"), lo)


def start(mid, match_name, markets, inputs, get_state, stake=None, market_key="OVER_UNDER_15", side="OVER"):
    """Start the worker for one match. inputs = dict(league, tempo, reads, pre_o25).
    get_state() -> current WATCH state dict (phase, minute_2h, score). Returns (ok, message)."""
    with _lock:
        if mid in ORDERS and ORDERS[mid]["status"] not in ("cancelled", "error", "expired"):
            return False, "already an order for this match"
        if market_key not in markets or (side == "UNDER" and market_key + "_U" not in markets):
            return False, f"no Betfair {market_key} {side.lower()} runner found"
        dry = OCFG["dry_run"]
        stake = float(OCFG["stake"] if stake is None else stake)
        if stake < 1:
            return False, "stake below Betfair's £1 minimum"
        if stake > OCFG["max_stake"]:
            return False, f"stake above the £{OCFG['max_stake']:.2f} cap in config.json"
        if not dry:
            funds = betfair_api.get_account_funds()
            bal = float(funds.get("availableToBetBalance") or 0)
            if bal < stake:
                return False, f"balance £{bal:.2f} is below the £{stake:.2f} stake"
        ORDERS[mid] = {"status": "starting", "mode": "DRY RUN" if dry else "LIVE", "match": match_name, "side": side,
                       "price": None, "matched": 0.0, "stake": stake, "min_price": None, "note": ""}
    mk = {k: markets[k] for k in (market_key, market_key + "_U") if k in markets}
    threading.Thread(target=_run, args=(mid, match_name, mk, inputs, get_state, dry, stake, market_key, side),
                     daemon=True).start()
    return True, "started"


def cancel(mid):
    if mid in ORDERS:
        ORDERS[mid]["cancel_requested"] = True


def _run(mid, match_name, markets, inputs, get_state, dry, stake, market_key="OVER_UNDER_15", side="OVER"):
    my_key = market_key + "_U" if side == "UNDER" else market_key
    market_id, sel = markets[my_key]
    o = ORDERS[mid]
    mode = o["mode"]
    t0 = time.time()
    bet_id, price = None, None
    base = {"mid": mid, "match": match_name, "mode": mode, "stake": stake, "side": side}
    # A replace leaves the matched part under the OLD bet id; carry it so matched/avg cover every bet id.
    prior = {"m": 0.0, "v": 0.0}

    def record(m, avg):
        tot = prior["m"] + m
        o["matched"] = round(tot, 2)
        o["avg_price"] = round((prior["v"] + m * avg) / tot, 2) if tot > 0 else None

    def finish(status, note, matched=None):
        o.update(status=status, note=note)
        if matched is not None:
            o["matched"] = matched
        _log({**base, "event": status, "price": price, "bet_id": bet_id, "matched": o["matched"], "note": note})

    try:
        while True:
            st = get_state() or {}
            m2 = st.get("minute_2h")
            minute = m2 or 0
            if o.get("cancel_requested"):
                reason = "cancelled by you"
            elif m2 is not None and m2 > OCFG["cancel_minute"]:
                reason = f"past minute {OCFG['cancel_minute']} of the 2nd half"
            elif st.get("score") and st.get("score") != inputs.get("ht_score", "0-0"):
                reason = f"score changed since half-time ({inputs.get('ht_score', '0-0')} -> {st.get('score')})"
            elif st.get("phase") == "finished":
                reason = "match finished"
            else:
                reason = None
            if reason:
                if bet_id and not dry:
                    try:
                        betfair_api.cancel_order(market_id, bet_id)
                    except Exception as e:
                        reason += f" (cancel error: {e})"
                    matched, _, _, avg = _order_state(market_id, bet_id)
                    record(matched, avg)
                finish("cancelled" if o["matched"] == 0 else "part-matched, rest cancelled", reason)
                return

            allpx = bf_live.prices(markets)
            ov, un = allpx.get(market_key) or {}, allpx.get(market_key + "_U") or {}
            res = model.evaluate(inputs["league"], minute, inputs["tempo"], inputs["reads"], ov.get("back"),
                                 inputs.get("pre_o25"), inputs.get("red_cards", 0), inputs.get("stats"), ov.get("lay"),
                                 inputs.get("ht_score", "0-0"), un.get("back"), un.get("lay"))
            px = un if side == "UNDER" else ov
            bb, bl = px.get("back"), px.get("lay")
            floor = res["min_price"]
            if res["verdict"] == "NO BET" or res.get("side") != side:
                reason = ("verdict turned NO BET: " + "; ".join(res["reasons"]) if res["verdict"] == "NO BET"
                          else f"verdict switched from {side} to {res.get('side')}")
                if bet_id and not dry:
                    try:
                        betfair_api.cancel_order(market_id, bet_id)
                    except Exception as e:
                        reason += f" (cancel error: {e})"
                    matched, _, _, avg = _order_state(market_id, bet_id)
                    record(matched, avg)
                finish("cancelled" if o["matched"] == 0 else "part-matched, rest cancelled", reason)
                return
            elapsed = time.time() - t0
            frac = min(1.0, elapsed / OCFG["ramp_seconds"])
            if m2 is not None and m2 >= OCFG["ramp_end_minute"]:
                frac = 1.0
            new_price = target(bb, bl, floor, frac)
            o.update(min_price=round(floor, 2), best_back=bb, best_lay=bl)

            if dry:
                if bb and price and bb >= price:
                    o.update(matched=stake, avg_price=price)
                    finish("matched (dry run)", f"best back {bb} reached our {price}")
                    return
                if new_price != price:
                    price = new_price
                    event = "would reprice" if o.get("posted") else "would post"
                    o.update(price=price, status="offering (dry run)", posted=True)
                    _log({**base, "event": event, "price": price,
                          "best_back": bb, "best_lay": bl, "min_price": round(floor, 2), "minute_2h": m2})
            else:
                if bet_id is None:
                    resp = betfair_api.place_limit_order(market_id, sel, "BACK", new_price, stake, "LAPSE")
                    bet_id = _bet_id(resp)
                    if not bet_id:
                        finish("error", f"placement failed: {str(resp)[:150]}")
                        return
                    price = new_price
                    o.update(price=price, status="offering", bet_id=bet_id)
                    _log({**base, "event": "posted", "price": price, "best_back": bb, "best_lay": bl,
                          "min_price": round(floor, 2), "minute_2h": m2, "bet_id": bet_id})
                else:
                    matched, remaining, found, avg = _order_state(market_id, bet_id)
                    record(matched, avg)
                    if o["matched"] >= stake - 0.01:
                        finish("matched", f"fully matched, average {o['avg_price']}")
                        return
                    if not found or remaining <= 0:
                        finish("matched" if o["matched"] else "lapsed",
                               "order gone from the book (suspension lapse or fill)")
                        return
                    if new_price != price:
                        resp = betfair_api.replace_order(market_id, bet_id, new_price)
                        nid = _bet_id(resp)
                        if nid:
                            prior["m"] += matched
                            prior["v"] += matched * avg
                            bet_id, price = nid, new_price
                            o.update(price=price, bet_id=bet_id)
                            _log({**base, "event": "repriced", "price": price, "best_back": bb, "best_lay": bl,
                                  "min_price": round(floor, 2), "minute_2h": m2, "bet_id": bet_id, "matched": matched})
            time.sleep(OCFG["reprice_seconds"])
    except Exception as e:
        # Leave nothing unmonitored: try to cancel a live order before giving up.
        note = f"{type(e).__name__}: {e}"[:200]
        if bet_id and not dry:
            try:
                betfair_api.cancel_order(market_id, bet_id)
                note += " (order cancelled)"
            except Exception:
                note += " (CANCEL FAILED: check Betfair now)"
        finish("error", note)

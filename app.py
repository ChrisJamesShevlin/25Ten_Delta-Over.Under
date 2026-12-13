"""Half-time reads: fair odds for 2+ more second-half goals (Over [HT goals + 1.5]) + a log of every read.

Run:  python3 app.py   then open http://127.0.0.1:8060
Local only. Places bets ONLY via the Offer button, and only when config orders.dry_run is false. Reads Flashscore pages (headless browser) and Betfair prices
(read-only calls) for the match you pick.
"""
import csv
import math
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, request, redirect, render_template_string, jsonify

import model
import ht20
import fs_live
import bf_live
import orders
import weather

LOG_DIR = Path(__file__).parent / "logs"   # its own git repo (private), gitignored here
LOG_DIR.mkdir(exist_ok=True)
LOG = LOG_DIR / "reads_log.csv"
# first-half stats, split by team: (stem, label); each stem has _home and _away fields
STATS = [("xg", "First-half xG"), ("xgot", "xG on target"), ("shots", "Total shots"), ("sot", "Shots on target"),
         ("big_chances", "Big chances"), ("box_touches", "Touches in opp. box"), ("corners", "Corners"),
         ("possession", "Possession %"), ("fouls", "Fouls"), ("errors_to_shot", "Errors leading to shot"),
         ("yellow_cards", "Yellow cards"), ("red_cards", "Red cards")]
STAT_FIELDS = [f"{k}_{side}" for k, _ in STATS for side in ("home", "away")]
FIELDS = ["id", "logged_at", "auto", "mid", "league", "home", "away", "ht_score", "line", "minute", "tempo", "reads", *[k for k, _ in model.CONFIG["ratings"]["keys"]], "pre_o25", "pre_o25_source",
          "weather_suggested", *STAT_FIELDS,
          "price", "lay", "bf_matched", "model_p", "fair", "min_price", "check_price", "signals", "themes", "themes_under", "under_price", "side", "verdict",
          "bet", "stake", "bet_price", "order_status",
          "notes", "final_goals", "result"]
LOG_LOCK = threading.Lock()
RESULT_CHECK_SECONDS = 600

app = Flask(__name__)

# ---- Flashscore fixtures + live watcher -------------------------------------
FIXTURES = {"loaded_at": None, "matches": [], "error": ""}
WATCH = {"mid": None, "league": None, "state": None, "updated": None, "error": "", "stop": False,
         "bf": None, "bf_error": "", "pre_o25": None, "markets": {},
         "weather": None, "weather_error": "", "pre_o25_source": "", "ht_score": None}


def _target(ht_score=None):
    """(state, Betfair market key, line) for the watched match's half-time score, e.g. ('1-0', 'OVER_UNDER_25', 2.5)."""
    ht = ht_score if ht_score is not None else WATCH.get("ht_score")
    if not ht:   # before half-time: show the line for the CURRENT score (provisional; the real one is fixed at the break)
        cur = (WATCH.get("state") or {}).get("score") or ""
        if ht_score is None and re.fullmatch(r"\d+-\d+", cur):
            line = model.line_for(model.norm_state(cur))
            return None, bf_live.market_key(line), line
        return None, "OVER_UNDER_15", 1.5
    state = model.norm_state(ht)
    line = model.line_for(state)
    return state, bf_live.market_key(line), line


def _tmarket():
    return (WATCH.get("bf") or {}).get(_target()[1]) or {}


def _umarket():
    """The Under runner of the same Over/Under market."""
    return (WATCH.get("bf") or {}).get(_target()[1] + "_U") or {}


def _result(final_goals, ht_score):
    """'over' if 2+ goals came after half-time."""
    ht = sum(int(x) for x in (ht_score or "0-0").split("-"))
    return "over" if int(final_goals) - ht >= 2 else "under"
WEATHER_EVERY_SECONDS = 600
BF_POLL_SECONDS = 10
POLL_SECONDS = 60


def _watch_loop(mid):
    last_weather = 0
    tried_fs_odds = False
    while WATCH["mid"] == mid and not WATCH["stop"]:
        try:
            st = fs_live.match_state(mid)
            WATCH.update(state=st, updated=datetime.now().strftime("%H:%M:%S"), error="")
            # half-time score: taken at the break (or the first 2nd-half score seen if the break was missed)
            if re.fullmatch(r"\d+-\d+", st.get("score") or "") and (
                    st.get("phase") == "half_time" or (st.get("phase") == "second_half" and not WATCH.get("ht_score"))):
                WATCH["ht_score"] = st["score"]
            # Betfair can only capture the pre-match price before kick-off; otherwise use Flashscore's bookmakers
            if not tried_fs_odds and st.get("phase") not in ("not_started",) and not WATCH.get("pre_o25"):
                tried_fs_odds = True
                try:
                    price, n = fs_live.pre_match_o25(mid)
                    if price and not WATCH.get("pre_o25"):
                        WATCH.update(pre_o25=price, pre_o25_source=f"Flashscore, {n} bookmakers")
                except Exception as e:
                    WATCH.update(error=f"pre-match odds: {type(e).__name__}: {e}"[:150])
            if st.get("venue_town") and time.time() - last_weather > WEATHER_EVERY_SECONDS:
                try:
                    w = weather.for_venue(st["venue_town"])
                    WATCH.update(weather=w, weather_error="" if w else f'no location found for {st["venue_town"]}')
                except Exception as e:
                    WATCH.update(weather_error=f"{type(e).__name__}: {e}"[:150])
                last_weather = time.time()
            _auto_log(mid)
            m2 = st.get("minute_2h")
            if st["phase"] == "finished" or (m2 is not None and m2 > model.CONFIG["max_minute"] + 2):
                break   # past the betting window: stop polling
        except Exception as e:  # keep watching through a bad poll
            WATCH.update(error=f"{type(e).__name__}: {e}"[:200])
        time.sleep(POLL_SECONDS)


def _betfair_loop(mid, home, away):
    markets = {}
    while WATCH["mid"] == mid and not WATCH["stop"]:
        try:
            if "OVER_UNDER_15" not in markets:
                markets = bf_live.find_markets(home, away)
                if not markets:
                    WATCH.update(bf_error=f"no Betfair Over/Under market found for {home} v {away} yet")
            if markets:
                px = bf_live.prices(markets)
                o25 = px.get("OVER_UNDER_25")
                if o25 and not o25["inplay"] and o25["back"] and o25["lay"]:
                    WATCH["pre_o25"] = round((o25["back"] + o25["lay"]) / 2, 2)   # frozen at kick-off
                    WATCH["pre_o25_source"] = "Betfair"
                WATCH.update(bf=px, bf_error="", markets=markets)
            st = WATCH.get("state") or {}
            m2 = st.get("minute_2h")
            if st.get("phase") == "finished" or (m2 is not None and m2 > model.CONFIG["max_minute"] + 2):
                break
        except Exception as e:
            WATCH.update(bf_error=f"{type(e).__name__}: {e}"[:200])
        time.sleep(BF_POLL_SECONDS)


def _in_window(st):
    """At half-time (covered score), or early in the 2nd half with no goal since the break, up to the betting cut-off."""
    ht = WATCH.get("ht_score")
    if not st or not ht or st.get("score") != ht or model.norm_state(ht) not in model.CONFIG["supported_states"]:
        return False
    if st.get("phase") == "half_time":
        return True
    m2 = st.get("minute_2h")
    return st.get("phase") == "second_half" and m2 is not None and m2 <= model.CONFIG["max_minute"]


def _auto_log(mid, force=False):
    """One log row per watched half-time (covered scores), kept up to date until the betting window closes.

    Written for EVERY such match, rated or not, bet or not: the passes are the control group that
    tells whether your tempo 2-3 reads beat the rest. The final score is filled in later by _result_loop."""
    st = WATCH.get("state") or {}
    inp = WATCH.get("inputs") or {"tempo": "", "reads": [], "notes": ""}
    if WATCH.get("mid") != mid:
        return
    if not _in_window(st):
        if force:   # Save pressed after the window: keep the half-time snapshot, only take your notes
            with LOG_LOCK:
                rows = read_log()
                for r in rows:
                    if r.get("mid") == mid and r.get("auto") == "yes":
                        r["notes"] = inp.get("notes", "")
                write_log(rows)
        return
    o15 = _tmarket()
    _, _, line = _target()
    m2 = st.get("minute_2h") if st.get("phase") == "second_half" else 0
    stats = st.get("stats") or {}
    red = (stats.get("red_cards_home") or 0) + (stats.get("red_cards_away") or 0)
    u = _umarket()
    res = model.evaluate(WATCH["league"], m2 or 0, num(inp["tempo"], int) or 2, inp["reads"], o15.get("back"),
                         WATCH.get("pre_o25"), red, stats, o15.get("lay"), WATCH.get("ht_score"),
                         u.get("back"), u.get("lay"))
    verdict = res["verdict"] if inp["tempo"] else "NO BET (tempo not picked)"
    o = orders.ORDERS.get(mid) or {}
    row = {"auto": "yes", "mid": mid, "league": WATCH["league"], "home": st.get("home", ""), "away": st.get("away", ""),
           "ht_score": WATCH.get("ht_score") or "", "line": line, "minute": m2 or 0, "tempo": inp["tempo"], "reads": "|".join(inp["reads"]), "notes": inp.get("notes", ""),
           **{k: "" for k, _ in model.CONFIG["ratings"]["keys"]}, **model.ratings_from_reads(inp["reads"]),
           "pre_o25": WATCH.get("pre_o25") or "", "pre_o25_source": WATCH.get("pre_o25_source", ""),
           "weather_suggested": (WATCH.get("weather") or {}).get("suggest", ""),
           **{k: stats.get(k, "") for k in STAT_FIELDS},
           "price": o15.get("back") or "", "lay": o15.get("lay") or "", "bf_matched": o15.get("matched") or "",
           "model_p": f'{res["p"]:.4f}', "fair": f'{res["fair"]:.2f}', "min_price": f'{res["min_price"]:.2f}',
           "check_price": f'{res["check_price"]:.2f}', "signals": len(res["signals"]), "themes": len(res["themes"]),
           "themes_under": len(res["themes_under"]), "under_price": u.get("back") or "",
           "side": res["side"] or "", "verdict": verdict,
           "bet": "yes" if (o.get("matched") or 0) > 0 else "no", "stake": o.get("matched") or "",
           "bet_price": o.get("avg_price") or "", "order_status": o.get("status", "")}
    with LOG_LOCK:
        rows = read_log()
        mine = next((r for r in rows if r.get("mid") == mid and r.get("auto") == "yes"), None)
        if mine:
            mine.update(row)
        else:
            row.update(id=str(max([int(r["id"]) for r in rows] or [0]) + 1),
                       logged_at=datetime.now().isoformat(timespec="seconds"), final_goals="", result="")
            rows.append(row)
        write_log(rows)


def _order_to_log(mid):
    """After the window closes the order can still finish (cancel/lapse): copy its final state into the row."""
    o = orders.ORDERS.get(mid)
    if not o:
        return
    with LOG_LOCK:
        rows = read_log()
        for r in rows:
            if r.get("mid") == mid and r.get("auto") == "yes":
                r.update(bet="yes" if (o.get("matched") or 0) > 0 else "no", stake=o.get("matched") or "",
                         bet_price=o.get("avg_price") or "", order_status=o.get("status", ""))
        write_log(rows)


def _result_loop():
    """Fill final_goals (full-time total) for auto rows once Flashscore shows the match finished; result = 2+ after HT."""
    while True:
        try:
            for r in read_log():
                if r.get("auto") != "yes" or r.get("final_goals") != "" or not r.get("mid"):
                    continue
                if (datetime.now() - datetime.fromisoformat(r["logged_at"])).total_seconds() < 45 * 60:
                    continue
                _order_to_log(r["mid"])
                st = fs_live.match_state(r["mid"])
                if st.get("phase") == "finished" and re.fullmatch(r"\d+-\d+", st.get("score") or ""):
                    goals = sum(int(x) for x in st["score"].split("-"))
                    with LOG_LOCK:
                        rows = read_log()
                        for x in rows:
                            if x["id"] == r["id"]:
                                x.update(final_goals=str(goals), result=_result(goals, x.get("ht_score")))
                        write_log(rows)
        except Exception as e:
            print("result check:", type(e).__name__, e, flush=True)
        time.sleep(RESULT_CHECK_SECONDS)


@app.post("/fixtures")
def load_fixtures():
    try:
        FIXTURES.update(matches=fs_live.list_matches(), loaded_at=datetime.now().strftime("%H:%M"), error="")
    except Exception as e:
        FIXTURES.update(error=f"{type(e).__name__}: {e}"[:200])
    return redirect("/")


@app.post("/watch")
def watch():
    mid = request.form.get("mid", "")
    match = next((m for m in FIXTURES["matches"] if m["mid"] == mid), None)
    if match:
        WATCH.update(mid=mid, league=match["league"], state=None, updated=None, error="", stop=False,
                     bf=None, bf_error="", pre_o25=None, markets={}, weather=None, weather_error="",
                     pre_o25_source="", inputs=None, ht_score=None)
        threading.Thread(target=_watch_loop, args=(mid,), daemon=True).start()
        threading.Thread(target=_betfair_loop, args=(mid, match["home"], match["away"]), daemon=True).start()
    return redirect("/")


@app.post("/unwatch")
def unwatch():
    WATCH.update(mid=None, state=None, stop=True)
    return redirect("/")


@app.get("/state")
def state():
    out = {k: WATCH[k] for k in ("mid", "league", "state", "updated", "error", "bf", "bf_error", "pre_o25", "pre_o25_source", "weather", "weather_error", "ht_score")}
    state_, key, line = _target()
    cur = (WATCH.get("state") or {}).get("score") or ""
    if re.fullmatch(r"\d+-\d+", cur):   # display always follows the LIVE score (the bet itself is fixed at the HT score)
        line = model.line_for(model.norm_state(cur))
        key = bf_live.market_key(line)
    out.update(line_key=key, line=line, supported=state_ in model.CONFIG["supported_states"] if state_ else None)
    o = orders.ORDERS.get(WATCH["mid"])
    out["order"] = {k: v for k, v in o.items() if k not in ("cancel_requested", "posted")} if o else None
    out["order_mode"] = "DRY RUN" if orders.OCFG["dry_run"] else "LIVE" 
    return jsonify(out)


@app.post("/order")
def order():
    """Offer the bet. Re-checks the verdict server-side with the live Betfair price first."""
    mid = WATCH["mid"]
    if not mid:
        return jsonify({"ok": False, "msg": "not watching a match"})
    data, _ = parse_form()
    o15, u = _tmarket(), _umarket()
    st = WATCH.get("state") or {}
    ht = WATCH.get("ht_score")
    minute = st.get("minute_2h") or 0
    res = model.evaluate(data["league"], minute, num(data["tempo"], int) or 2, data["reads"],
                         o15.get("back"), num(data["pre_o25"]), num(data.get("red_cards_total")) or 0, data["stats"],
                         o15.get("lay"), ht or "0-0", u.get("back"), u.get("lay"))
    if not data["tempo"]:
        return jsonify({"ok": False, "msg": "pick your tempo read first"})
    if not ht or st.get("score") != ht:
        return jsonify({"ok": False, "msg": "only at half-time or early 2nd half, with no goal since the break"})
    if res["verdict"] == "NO BET":
        return jsonify({"ok": False, "msg": "verdict is NO BET: " + "; ".join(res["reasons"])})
    if st.get("phase") in ("first_half", "not_started"):
        return jsonify({"ok": False, "msg": "only at half-time or early 2nd half"})
    inputs = {"ht_score": ht, "league": data["league"], "tempo": num(data["tempo"], int) or 2, "reads": data["reads"],
              "pre_o25": num(data["pre_o25"]), "red_cards": num(data.get("red_cards_total")) or 0, "stats": data["stats"]}
    stake = num(request.form.get("order_stake"))
    if stake is None:
        return jsonify({"ok": False, "msg": "enter a stake"})
    ok, msg = orders.start(mid, f'{data["home"]} v {data["away"]}', WATCH.get("markets") or {}, inputs,
                           lambda: WATCH.get("state") if WATCH["mid"] == mid else {"phase": "finished"}, stake,
                           _target()[1], res["side"])
    return jsonify({"ok": ok, "msg": msg})


@app.post("/order/cancel")
def order_cancel():
    if WATCH["mid"]:
        orders.cancel(WATCH["mid"])
    return jsonify({"ok": True})


@app.post("/calc")
def calc():
    """Live verdict for the current form values (used by the page's auto-refresh)."""
    try:
        data, res = parse_form()
    except Exception as e:
        return jsonify({"error": str(e)})
    st = WATCH.get("state") or {}
    if WATCH["mid"] and data["mid"] == WATCH["mid"]:
        WATCH["inputs"] = {"tempo": data["tempo"], "reads": data["reads"], "notes": data["notes"]}
        _auto_log(WATCH["mid"])
    if not data["tempo"]:
        res.update(verdict="NO BET", reasons=["pick your tempo read"])
    if WATCH["mid"] and st.get("phase") in ("first_half", "not_started"):
        res.update(verdict="WAIT", reasons=["waiting for half-time; the verdict appears at the break"])
    elif WATCH["mid"] and WATCH.get("ht_score") and st.get("score") and st.get("score") != WATCH["ht_score"]:
        res.update(verdict="NO BET", reasons=[f'goal since half-time ({WATCH["ht_score"]} -> {st["score"]})'])
    short = {"TAKE": "market at or above our minimum", "OFFER": "offer our price, wait for a layer",
             "WAIT": "until half-time"}.get(res["verdict"], (res["reasons"] or [""])[0])
    keep = ("verdict", "reasons", "p", "fair", "min_price", "check_price", "lam", "dist", "p_over05", "edge_pp", "ev_pct",
            "price", "applied", "league_be", "stat_detail", "market_p", "thesis_pts", "anchor", "signals", "themes", "signals_under", "themes_under", "side", "side_price", "lean")
    return jsonify({**{k: res.get(k) for k in keep}, "short": short})


def read_log():
    if not LOG.exists():
        return []
    with LOG.open() as f:
        return list(csv.DictReader(f))


def write_log(rows):
    with LOG.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def num(v, cast=float):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>25Ten Delta · Half-time</title>
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&family=IBM+Plex+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>
/* 25Ten Delta palette, same as the snooker site (theme.py) */
:root{--accent:#00ffc3;--accent-rgb:0,255,195;--accent-dim:#007a5e;--bg:#0d1117;--card:#161b22;--hover:#1c2333;--border:#30363d;
--border-subtle:#21262d;--text:#e6edf3;--muted:#8b949e;--dim:#484f58;--win:#3fb950;--loss:#f85149;--neutral:#e3b341;--lay:#ff5f9e;
--font:'IBM Plex Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;--mono:'IBM Plex Mono','SF Mono',Menlo,Consolas,monospace}
body{font-family:var(--font);background:var(--bg);color:var(--text);max-width:1100px;margin:18px auto;padding:0 16px}
a{color:var(--accent);text-decoration:none} a:hover{text-decoration:underline} h2{font-size:17px;margin-top:28px}
.brand{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin:0 0 6px}
.logo{font-size:18px;font-weight:700;color:var(--text);border:1.5px solid var(--accent);border-radius:3px;padding:4px 10px;
letter-spacing:-.3px;line-height:1;white-space:nowrap} .logo span{color:var(--accent)}
.subtitle{font-size:15px;color:var(--muted);font-weight:500}
.nav{margin-bottom:14px;font-size:14px;color:var(--dim)}
.card{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:12px 16px;margin:10px 0}
label{display:block;margin:4px 0 2px;color:var(--muted);font-size:12px}
input,select{font-family:var(--font);background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:4px;padding:6px;width:100%;box-sizing:border-box}
input:focus,select:focus{outline:none;border-color:var(--accent)}
.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:8px 12px}
.pair{display:flex;gap:6px} .pair input{min-width:0}
.row,.bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap} .bar{margin:6px 0 12px} .bar form{margin:0}
.grow{flex:1} .row select{flex:1;width:auto}
label.inline{display:flex;gap:6px;align-items:center;color:var(--muted);font-size:13px;margin:0} label.inline input{width:80px}
button{font-family:var(--font);font-weight:600;background:var(--accent);color:var(--bg);border:0;border-radius:4px;padding:8px 14px;cursor:pointer;margin:6px 0}
button:hover{filter:brightness(.9)}
button:disabled{background:var(--border-subtle);color:var(--dim);cursor:default;filter:none}
button.ghost{background:var(--card);color:var(--text);border:1px solid var(--border)} button.ghost:hover{background:var(--hover);filter:none}
button.danger{background:var(--loss);color:#fff} button.save{background:var(--win);color:var(--bg)}
.head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin:6px 0}
.teams{font-size:24px;font-weight:700;margin-right:10px}
.pill{font-size:12px;padding:3px 9px;border-radius:12px;background:var(--border-subtle);color:var(--muted);vertical-align:middle}
.pill-go{background:rgba(63,185,80,.15);color:var(--win)} .pill-warn{background:rgba(227,179,65,.15);color:var(--neutral)}
.chips{display:flex;gap:6px;flex-wrap:wrap} .chip{font-size:12px;background:var(--bg);border:1px solid var(--border);border-radius:12px;padding:3px 9px;color:var(--muted)}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:10px 0}
.tile{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:12px 14px}
.tile .k{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
.tile .v{font-size:34px;font-weight:700;margin:2px 0;font-family:var(--mono)}
.tile .s{font-size:12px;color:var(--muted)}
.sec{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin:4px 0 8px;font-weight:600}
.seg{display:flex;gap:6px;margin-bottom:12px} .seg label{margin:0} .seg input{display:none}
.seg span{display:inline-block;padding:7px 14px;border:1px solid var(--border);border-radius:4px;color:var(--muted);background:var(--bg);font-size:13px;cursor:pointer}
.seg span:hover{border-color:var(--accent-dim)}
.seg input:checked+span{background:rgba(var(--accent-rgb),.12);border-color:var(--accent);color:var(--accent)}
summary{cursor:pointer;color:var(--muted);font-size:13px} details .grid4{margin-top:10px}
.bet{color:var(--win)} .offer{color:var(--accent)} .wait{color:var(--muted)} .nobet{color:var(--loss)} .muted{color:var(--muted);font-size:13px}
table{border-collapse:collapse;width:100%;font-size:13px} td,th{border-bottom:1px solid var(--border-subtle);padding:5px;text-align:left}
th{color:var(--muted);font-weight:600}
.warn{color:var(--neutral)}
.tag{font-size:11px;font-weight:700;letter-spacing:.05em;padding:3px 8px;border-radius:4px;background:var(--border-subtle);color:var(--muted)}
.tag.live{background:var(--loss);color:#fff}
</style></head><body>
<div class="brand"><span class="logo">25Ten <span>Delta</span></span><span class="subtitle">{{ subtitle or "Half-time: 2+ more goals" }}</span></div>
<div class="nav"><a href="/">Live</a> · <a href="/summary">Summary</a> · <a href="/ht20">2-0 bot</a></div>
{{ body|safe }}
</body></html>"""


def _sel(f, k, v):
    return "selected" if f.get(k) == v else ""


HEAD_HTML = """<div class="head"><div><span id="teams" class="teams">Loading match...</span>
  <span id="phase" class="pill">...</span></div><div id="chips" class="chips"></div></div>
<div class="tiles">
  <div class="tile"><div class="k">Verdict</div><div class="v" id="v_verdict">-</div><div class="s" id="s_verdict"></div></div>
  <div class="tile"><div class="k" id="k_back">Betfair back Over</div><div class="v" id="v_back">-</div><div class="s" id="s_back"></div></div>
  <div class="tile"><div class="k">Value</div><div class="v" id="v_min">-</div><div class="s" id="s_min"></div></div>
  <div class="tile"><div class="k">Chance of 2+ goals</div><div class="v" id="v_p">-</div><div class="s" id="s_p"></div></div>
</div>"""


def form_html(f, res):
    cfg = model.CONFIG
    watching = bool(WATCH["mid"])
    h = []

    # ---- match picker (one row) ----
    h.append('<div class="bar"><form method="post" action="/fixtures"><button class="ghost">Load fixtures</button></form>')
    if FIXTURES["matches"]:
        h.append('<form method="post" action="/watch" class="grow row"><select name="mid">' + "".join(
            f'<option value="{m["mid"]}" {"selected" if m["mid"] == WATCH["mid"] else ""}>'
            f'{m["home"]} v {m["away"]} · {cfg["leagues"][m["league"]]["name"]} · {m["status"]}'
            f'{(" · " + m["score"]) if m["score"] else ""}</option>'
            for m in FIXTURES["matches"]) + '</select><button>Watch</button></form>')
    else:
        h.append(f'<span class="muted grow">{FIXTURES["error"] or "Load today&#39;s fixtures to pick a match"}</span>')
    if watching:
        h.append('<form method="post" action="/unwatch"><button class="ghost">Stop</button></form>')
    h.append('</div>')

    if watching:
        dry = orders.OCFG["dry_run"]
        h.append(HEAD_HTML)
        h.append(
            '<div class="card row">'
            f'<label class="inline">Stake £<input id="stakebox" type="number" step="0.5" min="1" '
            f'max="{orders.OCFG["max_stake"]}" value="{orders.OCFG["stake"]:.2f}"></label>'
            '<button type="button" id="offerbtn" disabled onclick="offer()">Offer bet</button>'
            +
            '<button type="button" class="danger" onclick="cancelOrder()">Cancel</button>'
            '<span id="orderline" class="muted grow">No order.</span></div>')
        h.append('<details class="card"><summary>Why · breakdown</summary><div id="why" class="muted"></div></details>')

    # ---- the form: tempo + reads up front, auto-filled inputs folded away ----
    h.append(f'<form method="post" action="/"><input type="hidden" name="mid" value="{f.get("mid") or WATCH["mid"] or ""}">')
    tempo = f.get("tempo", "")
    h.append('<div class="card"><div class="sec">Tempo</div><div class="seg">' + "".join(
        f'<label><input type="radio" name="tempo" value="{k}" {"checked" if tempo == k else ""}>'
        f'<span>{v["label"]}</span></label>'
        for k, v in cfg["tempo"].items()) + '</div>')
    h.append('<div class="sec">Your reads <span class="muted">(what Flashscore can&#39;t see)</span></div><div class="grid4">')
    chosen = set(f.get("reads", []))
    def read_select(g):
        opts = "".join(
            f'<option value="{g["key"]}:{o["key"]}" {"selected" if g["key"] + ":" + o["key"] in chosen else ""}>{o["label"]}</option>'
            for o in g["options"])
        return f'<div><label>{g["label"]}</label><select name="reads">{opts}</select></div>'
    for g in cfg["read_groups"]:
        if g["key"] != "weather":
            h.append(read_select(g))
    h.append('</div><div class="sec">How they are playing <span class="muted">(1 poor - 5 excellent, blank = average)</span></div><div class="grid4">')
    for k, lab in cfg["ratings"]["keys"]:
        opts = '<option value="">-</option>' + "".join(
            f'<option value="rating:{k}={n}" {"selected" if f"rating:{k}={n}" in chosen else ""}>{n}</option>' for n in range(1, 6))
        h.append(f'<div><label>{lab}</label><select name="reads">{opts}</select></div>')
    h.append('</div></div>')

    h.append(f'<details class="card" {"" if watching else "open"}><summary>Match inputs and first-half stats'
             f'{" (filled automatically)" if watching else ""}</summary><div class="grid4">')
    h.append('<div><label>League</label><select name="league">' + "".join(
        f'<option value="{k}" {_sel(f, "league", k)}>{v["name"]}</option>' for k, v in cfg["leagues"].items()) + "</select></div>")
    h.extend(read_select(g) for g in cfg["read_groups"] if g["key"] == "weather")
    for k, lab, typ in [("home", "Home", "text"), ("away", "Away", "text"), ("minute", "Minutes into 2nd half", "number"),
                        ("pre_o25", "Pre-match Over 2.5", "number"), ("ht_score", "Half-time score", "text"),
                        ("price", "Over (HT goals + 1.5) back price", "number"),
                        ("under_price", "Under (HT goals + 1.5) back price", "number")]:
        h.append(f'<div><label>{lab}</label><input name="{k}" type="{typ}" step="0.01" '
                 f'value="{f.get(k, {"minute": "0", "ht_score": "0-0"}.get(k, ""))}"></div>')
    for k, lab in STATS:
        h.append(f'<div><label>{lab} <span class="muted">home / away</span></label><div class="pair">'
                 f'<input name="{k}_home" type="number" step="0.01" value="{f.get(k + "_home", "")}">'
                 f'<input name="{k}_away" type="number" step="0.01" value="{f.get(k + "_away", "")}"></div></div>')
    h.append(f'</div><label>Notes</label><input name="notes" value="{f.get("notes", "")}"></details>')

    h.append('<div class="row"><input type="hidden" name="bet" id="betflag" value="no">'
             '<input type="hidden" name="stake" id="betstake" value="">')
    if not watching:
        h.append('<button name="action" value="calc">Calculate</button>')
    h.append('<button class="save" name="action" value="save">Save read to log</button></div>')

    if res and not watching:
        cls = "nobet" if res["verdict"] == "NO BET" else ("bet" if res["verdict"] == "TAKE" else "offer")
        d = res["dist"]
        price = "-" if res["price"] is None else f'{res["price"]:.2f}'
        h.append(
            '<div class="tiles">'
            f'<div class="tile"><div class="k">Verdict</div><div class="v {cls}">{res["verdict"]}</div></div>'
            f'<div class="tile"><div class="k">Price entered</div><div class="v">{price}</div></div>'
            + (f'<div class="tile"><div class="k">Value</div><div class="v bet">{res["side"]}</div><div class="s">back {res["side"].title()} at {res["min_price"]:.2f} or better</div></div>'
               if res["verdict"] in ("TAKE", "OFFER") else
               '<div class="tile"><div class="k">Value</div><div class="v nobet">NO</div><div class="s">' + "; ".join(res["reasons"]) + '</div></div>') +
            f'<div class="tile"><div class="k">Chance of 2+ goals</div><div class="v">{res["p"]*100:.0f}%</div>'
            f'<div class="s">exp. goals {res["lam"]:.2f}</div></div></div>'
            '<details class="card"><summary>Why · breakdown</summary><div class="muted">'
            + "; ".join(res["reasons"]) +
            f'<br>0 / 1 / 2 / 3+ goals: {" / ".join(f"{x*100:.0f}%" for x in d)}'
            f'<br>Applied: '
            + ", ".join(f"{l} ×{m:.2f}" for l, m in res["applied"]) + '</div></details>')
    h.append("</form>")
    if watching:
        h.append(LIVE_JS)
    return "".join(h)


LIVE_JS = """<script>
const $=id=>document.getElementById(id);
const setv=(n,v)=>{const i=document.querySelector('form[action="/"] [name='+n+']'); if(i && v!==undefined && v!==null) i.value=v;};
let weatherTouched=false, last=null;
async function poll(){
  try{
    const d=await (await fetch('/state')).json(); last=d; const s=d.state;
    if(s){
      $('teams').textContent=s.home+'  '+(s.score||'v')+'  '+s.away;
      $('phase').textContent=s.status||'';
      $('phase').className='pill '+(s.phase==='half_time'?'pill-go':s.phase==='second_half'?'pill-warn':'');
      setv('home',s.home); setv('away',s.away); setv('league',d.league);
      if(s.minute_2h!==null) setv('minute',s.minute_2h);
      for(const [k,v] of Object.entries(s.stats||{})) setv(k,v);
    }
    const o15=(d.bf||{})[d.line_key], w=d.weather; lineTxt='Over '+d.line;
    if(d.ht_score) setv('ht_score',d.ht_score);
    $('k_back').textContent='Betfair back '+lineTxt+(d.ht_score?' (HT '+d.ht_score+')':'');
    if(d.pre_o25) setv('pre_o25',d.pre_o25);
    if(o15&&o15.back) setv('price',o15.back);
    const u15=(d.bf||{})[d.line_key+'_U']; underTxt='Under '+d.line;
    if(u15&&u15.back) setv('under_price',u15.back);
    const chips=[];
    if(w) chips.push(w.temp_c+'°C · '+w.suggest+(weatherTouched?' (yours)':''));
    if(o15) chips.push('£'+(o15.matched/1000).toFixed(1)+'k matched');
    if(d.pre_o25) chips.push('pre-match O2.5 '+d.pre_o25+(d.pre_o25_source?' ('+d.pre_o25_source+')':''));
    if(s&&s.stats&&s.stats.xg_home!==undefined) chips.push('1st-half xG '+s.stats.xg_home+' / '+s.stats.xg_away);
    if(d.updated) chips.push('updated '+d.updated);
    if(d.error||d.bf_error) chips.push('<span class=warn>'+(d.error||d.bf_error)+'</span>');
    $('chips').innerHTML=chips.map(c=>'<span class=chip>'+c+'</span>').join('');
    $('v_back').textContent=o15&&o15.back?o15.back.toFixed(2):'-';
    $('s_back').textContent=o15?('lay '+o15.lay+' · £'+o15.back_size+' available'+(u15&&u15.back?' · '+underTxt+' back '+u15.back.toFixed(2):'')):(d.bf_error||'loading');
    const wsel=[...document.querySelectorAll('select[name=reads]')].find(x=>x.options[0].value.startsWith('weather:'));
    if(w&&wsel&&!weatherTouched) wsel.value='weather:'+w.suggest;
    const o=d.order;
    $('orderline').innerHTML=o?('<b>'+o.mode+'</b> '+o.status+(o.price?' @ '+o.price:'')+' · matched £'+(o.matched||0).toFixed(2)+'/'+o.stake.toFixed(2)+(o.note?' · '+o.note:'')):'No order.';
    if(o){ $('betflag').value=(o.matched||0)>0?'yes':'no'; $('betstake').value=o.matched||''; }
    await liveCalc();
  }catch(e){}
}
let lineTxt='Over 1.5', underTxt='Under 1.5', betSide=null;
document.addEventListener('change',e=>{ if(e.isTrusted&&e.target.name==='reads'&&e.target.value.startsWith('weather:')) weatherTouched=true; });
async function liveCalc(){
  const f=document.querySelector('form[action="/"]');
  const v=await (await fetch('/calc',{method:'POST',body:new FormData(f)})).json(); if(v.error) return;
  const d=v.dist||[0,0,0,0], cls={'TAKE':'bet','OFFER':'offer','WAIT':'wait'}[v.verdict]||'nobet';
  $('v_verdict').textContent=v.verdict; $('v_verdict').className='v '+cls;
  $('s_verdict').textContent=v.short||'';
  $('offerbtn').disabled=!(v.verdict==='TAKE'||v.verdict==='OFFER');
  const yes=(v.verdict==='TAKE'||v.verdict==='OFFER');
  betSide=v.side;
  $('v_min').textContent=v.verdict==='WAIT'?'-':(yes?v.side:'NO'); $('v_min').className='v '+(v.verdict==='WAIT'?'wait':(yes?'bet':'nobet'));
  $('s_min').textContent=yes?('back '+(v.side==='UNDER'?underTxt:lineTxt)+' at '+v.min_price.toFixed(2)+' or better'):(v.verdict==='WAIT'?'at half-time':'');
  $('v_p').textContent=(v.p*100).toFixed(0)+'%'; $('s_p').textContent='exp. goals '+v.lam.toFixed(2)+' rest of match';
  const wx=last&&last.weather;
  const leanTxt={'GOALS':'expects goals (Under bets only)','QUIET':'expects a quiet half (Over bets only)','NONE':'no clear lean (no bet)'}[v.lean]||'unknown (no Betfair price)';
  $('why').innerHTML=(v.reasons||[]).join('; ')+'<br>Market lean: '+leanTxt+'<br>0 / 1 / 2 / 3+ goals: '+d.map(x=>(x*100).toFixed(0)+'%').join(' / ')+
    ''+
    (wx?'<br>Weather: '+wx.town+' '+wx.temp_c+'°C, rain 3h '+wx.rain_3h_mm+'mm / 24h '+wx.rain_24h_mm+'mm, wind '+wx.wind_kmh+' km/h (gusts '+wx.gust_kmh+') → '+wx.suggest+' ('+wx.why+')':'')+
    '<br>Your signals pointing to goals ('+(v.themes||[]).length+' themes): '+((v.signals||[]).join(', ')||'none')+
    '<br>Your signals pointing to a quiet 2nd half ('+(v.themes_under||[]).length+' themes): '+((v.signals_under||[]).join(', ')||'none')+
    '<br>Applied: '+(v.applied||[]).map(a=>a[0]+' ×'+a[1].toFixed(3)).join(', ')+
    ((v.stat_detail||[]).length?'<br>First-half stats (measured weights, change in log-odds): '+v.stat_detail.map(x=>x[0].replace(' (both)','')+' '+x[1]+' ('+(x[2]>=0?'+':'')+x[2].toFixed(3)+')').join(', '):'');
}
async function offer(){
  const stk=$('stakebox').value;
  if(!confirm('Offer £'+stk+' on '+(betSide==='UNDER'?underTxt:lineTxt)+' at our price? This is a real bet on Betfair.')) return;
  const fd=new FormData(document.querySelector('form[action="/"]')); fd.append('order_stake',stk);
  const v=await (await fetch('/order',{method:'POST',body:fd})).json();
  $('orderline').textContent=(v.ok?'Order started: ':'Not placed: ')+v.msg; poll();
}
async function cancelOrder(){ await fetch('/order/cancel',{method:'POST'}); poll(); }
document.addEventListener('change',e=>{ if(e.target.closest('form[action="/"]')) liveCalc(); });
poll(); setInterval(poll,10000);
</script>"""


def _live_lay(data, under=False):
    """Best lay from the live Betfair poll when the form is for the watched match (form only carries the back)."""
    if WATCH.get("mid") and data.get("mid") == WATCH["mid"]:
        return (_umarket() if under else _tmarket()).get("lay")
    return None


def parse_form():
    f = request.form
    data = {k: f.get(k, "") for k in ["mid", "league", "home", "away", "minute", "tempo", "price", "under_price", "pre_o25", "notes", "bet", "stake", "ht_score"] + STAT_FIELDS}
    if WATCH.get("mid") and data["mid"] == WATCH["mid"] and WATCH.get("ht_score"):
        data["ht_score"] = WATCH["ht_score"]
    data["ht_score"] = data["ht_score"] or "0-0"
    data["reads"] = [r for r in f.getlist("reads") if r and not r.endswith(":unset")]
    data["red_cards_total"] = (num(data["red_cards_home"]) or 0) + (num(data["red_cards_away"]) or 0)
    data["stats"] = {k: num(data[k]) for k in STAT_FIELDS}
    res = model.evaluate(data["league"], num(data["minute"], int) or 0, num(data["tempo"], int) or 2,
                         data["reads"], num(data["price"]), num(data["pre_o25"]),
                         num(data.get("red_cards_total")) or 0, data["stats"], _live_lay(data), data["ht_score"],
                         num(data["under_price"]), _live_lay(data, under=True))
    # reference: break-even for an average match at this HT score in this league at this minute (no O2.5, tempo, reads)
    res["league_be"] = model.evaluate(data["league"], num(data["minute"], int) or 0, 2, [], state=data["ht_score"])["min_price"]
    return data, res


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "GET":
        return render_template_string(PAGE, body=form_html({"league": "E3", "tempo": "", "minute": "0"}, None))
    data, res = parse_form()
    if request.form.get("action") == "save" and WATCH["mid"] and data["mid"] == WATCH["mid"]:
        WATCH["inputs"] = {"tempo": data["tempo"], "reads": data["reads"], "notes": data["notes"]}
        _auto_log(WATCH["mid"], force=True)
        return redirect("/")
    if request.form.get("action") == "save":
        rows = read_log()
        rows.append({
            "id": str(max([int(r["id"]) for r in rows] or [0]) + 1),
            "logged_at": datetime.now().isoformat(timespec="seconds"),
            "mid": data["mid"],
            "league": data["league"], "home": data["home"], "away": data["away"],
            "ht_score": data["ht_score"], "line": res["line"],
            "minute": data["minute"], "tempo": data["tempo"], "reads": "|".join(data["reads"]), "pre_o25": data["pre_o25"],
            **{k: "" for k, _ in model.CONFIG["ratings"]["keys"]}, **model.ratings_from_reads(data["reads"]),
            **{s: data[s] for s in STAT_FIELDS},
            "price": data["price"], "model_p": f'{res["p"]:.4f}', "fair": f'{res["fair"]:.2f}',
            "min_price": f'{res["min_price"]:.2f}', "check_price": f'{res["check_price"]:.2f}',
            "under_price": data["under_price"], "side": res["side"] or "",
            "verdict": res["verdict"], "bet": data["bet"], "stake": data["stake"],
            "notes": data["notes"], "final_goals": "", "result": "",
        })
        with LOG_LOCK:
            write_log(rows)
        return redirect("/")
    return render_template_string(PAGE, body=form_html(data, res))


@app.route("/results", methods=["GET", "POST"])
def results():
    rows = read_log()
    if request.method == "POST":
        for r in rows:
            v = request.form.get(f"fg_{r['id']}", "").strip()
            if v != "":
                r["final_goals"] = v
                r["result"] = _result(v, r.get("ht_score"))
        write_log(rows)
        return redirect("/results")
    open_rows = [r for r in rows if r["final_goals"] == ""]
    h = ['<h2>Enter full-time total goals (a bet wins on 2+ goals after half-time)</h2><form method="post"><table>'
         '<tr><th>#</th><th>Logged</th><th>Match</th><th>HT</th><th>Tempo</th><th>Price</th><th>Min</th><th>Verdict</th><th>Bet</th><th>Final goals</th></tr>']
    for r in open_rows:
        h.append(f'<tr><td>{r["id"]}</td><td>{r["logged_at"][:16]}</td><td>{r["home"]} v {r["away"]}</td><td>{r.get("ht_score") or "0-0"}</td><td>{r["tempo"]}</td>'
                 f'<td>{r["price"]}</td><td>{r["min_price"]}</td><td>{r["verdict"]}</td><td>{r["bet"]}</td>'
                 f'<td><input name="fg_{r["id"]}" type="number" min="0" style="width:70px"></td></tr>')
    h.append("</table>")
    h.append('<button>Save results</button>' if open_rows else '<p class="muted">Nothing waiting for a result.</p>')
    h.append("</form>")
    return render_template_string(PAGE, body="".join(h))


HT20_BODY = """
<style>
.ogrid{display:grid;gap:16px;grid-template-columns:repeat(2,minmax(0,1fr))}
.oc{--side:var(--accent);--side-rgb:var(--accent-rgb);background:var(--card);border:1px solid var(--border-subtle);border-left:3px solid var(--side);border-radius:10px;overflow:hidden}
.oc-head{display:flex;align-items:center;gap:10px;padding:14px 18px;background:linear-gradient(90deg,rgba(var(--side-rgb),.10),transparent 62%)}
.oc-badge{font-family:var(--mono);font-size:10px;font-weight:600;letter-spacing:.12em;padding:3px 8px;border-radius:4px;color:var(--side);border:1px solid var(--side);background:rgba(var(--side-rgb),.09)}
.oc-who{font-size:16px;font-weight:600;letter-spacing:-.01em}.oc-vs{color:var(--muted);font-size:13px}
.oc-tto{margin-left:auto;font-family:var(--mono);font-size:12px;color:var(--muted);white-space:nowrap}
.oc-stats{display:flex;gap:30px;padding:4px 18px 16px;align-items:flex-start;flex-wrap:wrap}
.oc-lab{color:var(--muted);font-size:11px;letter-spacing:.09em;text-transform:uppercase}
.oc-stat{font-family:var(--mono);font-size:26px;font-weight:500;line-height:1.15;margin-top:2px}
.oc-stat.side{color:var(--side)}.oc-stat.mut{color:var(--muted);font-size:22px}
.oc-sub{color:var(--muted);font-size:11px}
.oc-pill{font-family:var(--mono);font-size:10px;letter-spacing:.1em;padding:3px 9px;border-radius:20px;border:1px solid currentColor;white-space:nowrap;vertical-align:middle}
.oc-pill.matched{color:var(--side);background:rgba(var(--side-rgb),.12);font-weight:600}.oc-pill.part{color:var(--side)}
.oc-pill.resting{color:var(--neutral)}.oc-pill.none{color:var(--loss)}
.oc-bar{height:3px;border-radius:2px;background:var(--hover);margin-top:9px;width:110px;overflow:hidden}.oc-bar i{display:block;height:100%;background:var(--side)}
.oc-rows{padding:0 18px 6px;border-top:1px solid var(--border-subtle)}
.oc-row{display:flex;align-items:baseline;gap:14px;padding:10px 0;border-bottom:1px solid var(--border-subtle)}.oc-row:last-child{border-bottom:0}
.oc-k{width:82px;flex:none;color:var(--dim);font-size:11px;letter-spacing:.06em}.oc-v{font-family:var(--mono);font-size:14px}
.oc-sep{color:var(--dim);margin:0 4px}
.oc-bookhead{font-size:11.5px;color:var(--muted);margin-bottom:7px}.oc-bookhead b{font-family:var(--mono);font-size:13px;color:var(--text);font-weight:500}
.oc-ladder{display:flex;flex-direction:column;gap:2px}
.oc-lrow{display:grid;grid-template-columns:1fr 52px 52px 1fr;align-items:center;gap:4px}
.oc-lcell{position:relative;height:17px;display:flex;align-items:center}
.oc-lcell span{position:relative;font-family:var(--mono);font-size:10.5px;color:var(--muted);padding:0 5px}
.oc-lcell i{position:absolute;top:1px;bottom:1px;border-radius:2px}
.oc-lcell.back{justify-content:flex-end}.oc-lcell.back i{right:0;background:rgba(var(--accent-rgb),.16)}
.oc-lcell.lay i{left:0;background:rgba(255,95,158,.16)}
.oc-lpx{font-family:var(--mono);font-size:12px;text-align:center;padding:1px 0;border-radius:3px}
.oc-lpx.back{color:var(--accent);background:rgba(var(--accent-rgb),.07)}.oc-lpx.lay{color:var(--lay);background:rgba(255,95,158,.07)}
.oc-lpx.mine{outline:1px solid currentColor;font-weight:600}
.oc-note{color:var(--muted);font-size:11.5px;margin-top:3px}
.oc-foot{display:flex;align-items:center;gap:8px;padding:9px 18px;background:rgba(255,255,255,.015);border-top:1px solid var(--border-subtle);font-family:var(--mono);font-size:11px;color:var(--dim)}
.oc-dot{width:7px;height:7px;border-radius:50%;background:var(--win)}.oc-dot.done{background:var(--muted)}
@media(max-width:900px){.ogrid{grid-template-columns:1fr}}
/* 2-0 bot page: teal is the positive colour here (LIVE, matched, won, profit); lay stays Betfair pink */
.bet{color:var(--accent)} .oc-dot{background:var(--accent)} .oc-dot.done{background:var(--muted)}
</style>
<style>
.sb{display:grid;grid-template-columns:1.3fr repeat(4,1fr) 1.2fr;background:var(--card);border:1px solid var(--border);border-radius:10px;overflow:hidden;margin:8px 0 6px}
.sb>div{padding:14px 18px;border-right:1px solid var(--border-subtle)}.sb>div:last-child{border-right:0}
.sb-l{color:var(--muted);font-size:10.5px;letter-spacing:.12em;text-transform:uppercase}
.sb-v{font-family:var(--mono);font-size:22px;font-weight:500;margin-top:4px;line-height:1.2}
.sb-s{color:var(--muted);font-size:11px;margin-top:3px}
.live-dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--accent);margin-right:8px;vertical-align:middle;box-shadow:0 0 0 0 rgba(var(--accent-rgb),.6);animation:pulse 1.8s infinite}
.live-dot.off{background:var(--loss);animation:none}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(var(--accent-rgb),.55)}70%{box-shadow:0 0 0 8px rgba(var(--accent-rgb),0)}100%{box-shadow:0 0 0 0 rgba(var(--accent-rgb),0)}}
.rule{color:var(--muted);font-size:12px;margin:8px 2px 0}.rule b{color:var(--text);font-weight:600}
.sh{display:flex;align-items:center;gap:10px;font-size:11px;font-weight:600;letter-spacing:.12em;color:var(--muted);text-transform:uppercase;margin:30px 0 10px}
.sh::after{content:'';flex:1;height:1px;background:var(--border-subtle)}
.cnt{font-family:var(--mono);font-size:10.5px;color:var(--accent);background:rgba(var(--accent-rgb),.08);border:1px solid rgba(var(--accent-rgb),.3);border-radius:10px;padding:1px 8px;letter-spacing:0}
.board{background:var(--card);border:1px solid var(--border);border-radius:10px;overflow:hidden}
.grp{padding:9px 18px 7px;font-size:10.5px;letter-spacing:.12em;text-transform:uppercase;color:var(--dim);background:rgba(255,255,255,.015);border-bottom:1px solid var(--border-subtle)}
.fx{display:grid;grid-template-columns:118px 64px 1fr 72px 1fr 1.25fr 190px;align-items:center;gap:12px;padding:11px 18px;border-bottom:1px solid var(--border-subtle);border-left:3px solid transparent}
.fx:last-child{border-bottom:0}.fx:hover{background:var(--hover)}
.fx.hl{border-left-color:var(--accent);background:linear-gradient(90deg,rgba(var(--accent-rgb),.07),transparent 55%)}
.lg{font-size:10.5px;letter-spacing:.06em;color:var(--muted);border:1px solid var(--border);border-radius:4px;padding:2px 7px;white-space:nowrap;justify-self:start}
.st{font-family:var(--mono);font-size:12px;color:var(--muted);white-space:nowrap}
.st.live{color:var(--loss)}.st.live i{display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--loss);margin-right:6px;vertical-align:middle;animation:blink 1.2s infinite}
@keyframes blink{50%{opacity:.25}}
.st.ht{color:var(--neutral);font-weight:600}
.tm{font-size:14px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.tm.h{text-align:right}
.sc{font-family:var(--mono);font-size:17px;font-weight:600;text-align:center;background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:4px 0;letter-spacing:.04em}
.sc.ns{color:var(--dim);font-size:13px;font-weight:400}
.pb{display:flex;align-items:center;gap:10px}
.pt{flex:1;height:6px;border-radius:3px;background:var(--bg);border:1px solid var(--border-subtle);overflow:hidden}
.pt i{display:block;height:100%;border-radius:3px;background:linear-gradient(90deg,rgba(var(--accent-rgb),.35),var(--accent))}
.pv{font-family:var(--mono);font-size:12.5px;width:40px;text-align:right;color:var(--text)}
.chip{font-family:var(--mono);font-size:10px;font-weight:600;letter-spacing:.1em;padding:3px 9px;border-radius:20px;white-space:nowrap}
.chip.hit{color:var(--bg);background:var(--accent)}.chip.miss{color:var(--loss);border:1px solid rgba(248,81,73,.5)}
.bn{font-size:11.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.bn.on{color:var(--accent)}.bn.wt{color:var(--neutral)}
.empty{border:1px dashed var(--border);border-radius:10px;padding:22px;text-align:center;color:var(--muted);font-size:13px}
.rt{width:100%;border-collapse:collapse;font-size:13px}
.rt th{font-size:10.5px;letter-spacing:.1em;text-transform:uppercase;color:var(--dim);font-weight:600;text-align:left;padding:10px 12px;border-bottom:1px solid var(--border)}
.rt td{padding:10px 12px;border-bottom:1px solid var(--border-subtle);white-space:nowrap}.rt th{white-space:nowrap}.rt td.wrap{white-space:normal;width:30%}.rt tr:last-child td{border-bottom:0}.rt tr:hover td{background:var(--hover)}
.rt .n{font-family:var(--mono);text-align:right}.rt th.n{text-align:right}
.rp{font-family:var(--mono);font-size:10px;font-weight:600;letter-spacing:.1em;padding:2px 8px;border-radius:20px;border:1px solid currentColor}
.rp.w{color:var(--accent);background:rgba(var(--accent-rgb),.1)}.rp.l{color:var(--loss)}.rp.s{color:var(--dim)}.rp.p{color:var(--neutral)}
.pos{color:var(--accent)}.neg{color:var(--loss)}
@media(max-width:1000px){.sb{grid-template-columns:1fr 1fr 1fr}.fx{grid-template-columns:90px 54px 1fr 64px 1fr;}.fx .pb,.fx .bn{grid-column:span 5}}
</style>
<div class="sb">
 <div><div class="sb-l">2-0 bot</div><div class="sb-v"><span class="live-dot" id="s_dot"></span><span id="s_mode">-</span></div><div class="sb-s" id="s_poll">starting...</div></div>
 <div><div class="sb-l">Balance</div><div class="sb-v" id="s_bal">-</div><div class="sb-s">available to bet</div></div>
 <div><div class="sb-l">Bets today</div><div class="sb-v" id="s_today">-</div><div class="sb-s" id="s_cap"></div></div>
 <div><div class="sb-l">Profit / loss</div><div class="sb-v" id="s_pnl">-</div><div class="sb-s" id="s_settled"></div></div>
 <div><div class="sb-l">ROI</div><div class="sb-v" id="s_roi">-</div><div class="sb-s" id="s_won"></div></div>
 <div><div class="sb-l">Working</div><div class="sb-v" id="s_work">0</div><div class="sb-s" id="s_worksub">no orders on the exchange</div></div>
</div>
<div class="rule" id="s_rule"></div>
<div class="warn" id="s_err" style="margin-top:6px"></div>
<div class="sh">Working orders <span class="cnt" id="c_orders">0</span></div><div id="b_orders"></div>
<div class="sh">Today <span class="cnt" id="c_fix">0</span></div><div id="b_fix"></div>
<div class="sh">Results <span class="cnt" id="c_res">0</span></div><div id="b_results"></div>
<script>
const $=id=>document.getElementById(id);
const f2=x=>(x===''||x==null)?'-':(+x).toFixed(2);
const money=x=>(x<0?'-':'')+'£'+Math.abs(x).toFixed(2);
const LG={E0:'Premier League',E1:'Championship',E2:'League One',E3:'League Two'};
function esc(x){return String(x==null?'':x).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function ladder(b){
  const bk=b.backs||[], ly=b.lays||[]; if(!bk.length&&!ly.length) return '<div class="oc-note">no prices on offer</div>';
  const big=Math.max(1,...bk.map(x=>x[1]),...ly.map(x=>x[1])), ours=+b.price, rows=[];
  for(let i=0;i<Math.max(bk.length,ly.length);i++){ const B=bk[i]||[null,0], L=ly[i]||[null,0];
    rows.push('<div class="oc-lrow"><div class="oc-lcell back">'+(B[0]?'<i style="width:'+(B[1]/big*100).toFixed(0)+'%"></i><span>£'+B[1].toLocaleString()+'</span>':'')+'</div>'+
      '<div class="oc-lpx back'+(B[0]&&B[0]===ours?' mine':'')+'">'+(B[0]||'')+'</div><div class="oc-lpx lay'+(L[0]&&L[0]===ours?' mine':'')+'">'+(L[0]||'')+'</div>'+
      '<div class="oc-lcell lay">'+(L[0]?'<i style="width:'+(L[1]/big*100).toFixed(0)+'%"></i><span>£'+L[1].toLocaleString()+'</span>':'')+'</div></div>'); }
  return '<div class="oc-ladder">'+rows.join('')+'</div>';
}
function card(b){
  const stake=+(b.stake||1), m=+(b.matched||0), avg=+(b.avg_price||0), px=avg||+(b.price||0);
  const working=['offering','taking','starting'].includes(b.status);
  const lab=m>=stake-0.01?['MATCHED','matched']:(m>0.009?['PART MATCHED','part']:(working?['UNMATCHED','resting']:['NO ORDER','none']));
  const win=m>0.009?m*(avg-1):stake*((+b.price||1)-1);
  const ph=b.live_phase, st=ph==='half_time'?'half-time':(ph==='live'?(b.live_status+"' 2nd half"):(ph==='finished'?'full time':(b.live_status||'')));
  const plan=(m>=stake-0.01)?'position on: nothing left to work, waiting for the result':b.status==='taking'?'restart: taking the best back (min '+(+d0.cfg.under_min).toFixed(2)+')':(b.status==='offering'?'break: offering inside the spread, stepping to best back ('+Math.round((+b.ramp||0)*100)+'% of the way)':(b.note||b.status));
  const spr=+b.spread||0;
  return '<div class="oc"><div class="oc-head"><span class="oc-badge">BACK</span><span class="oc-who">Under 3.5</span>'+
    '<span class="oc-vs">'+esc(b.match)+' · '+esc(b.league)+'</span><span class="oc-tto">'+esc(b.live_score||b.ht_score)+' · '+esc(st)+'</span></div>'+
    '<div class="oc-stats"><div><div class="oc-lab">Over 3.5 at HT</div><div class="oc-stat mut">'+f2(b.over_back)+'</div><div class="oc-sub">rule needs under '+(+d0.cfg.over_max).toFixed(2)+'</div></div>'+
    '<div><div class="oc-lab">Your price</div><div class="oc-stat side">'+(px?px.toFixed(2):'-')+'</div></div>'+
    '<div><div class="oc-lab">Stake</div><div class="oc-stat">£'+stake.toFixed(2)+'</div><div class="oc-sub">wins £'+win.toFixed(2)+'</div></div>'+
    '<div><div class="oc-lab">Status</div><div class="oc-stat"><span class="oc-pill '+lab[1]+'">'+lab[0]+'</span></div>'+
    '<div class="oc-bar"><i style="width:'+Math.min(100,m/stake*100).toFixed(0)+'%"></i></div><div class="oc-sub">£'+m.toFixed(2)+' of £'+stake.toFixed(2)+' matched</div></div></div>'+
    '<div class="oc-rows">'+
    (working?'<div class="oc-row"><span class="oc-k">Book</span><span class="oc-v" style="flex:1"><div class="oc-bookhead">last traded <b>'+(b.ltp||'-')+'</b><span class="oc-sep">|</span>'+spr+' tick'+(spr===1?'':'s')+' apart<span class="oc-sep">|</span>£'+(+b.total_matched||0).toLocaleString()+' matched in this market</div>'+ladder(b)+'</span></div>':'')+
    (m>0.009?'<div class="oc-row"><span class="oc-k">Matched</span><span class="oc-v">£'+m.toFixed(2)+' @ '+avg.toFixed(2)+'</span></div>':'')+
    '<div class="oc-row"><span class="oc-k">Plan</span><span class="oc-v" style="font-family:var(--font);font-size:13px">'+esc(plan)+'<div class="oc-note">wins with 0 or 1 more goal · cancels on a goal before matching</div></span></div></div>'+
    '<div class="oc-foot"><span class="oc-dot'+(working?'':' done')+'"></span>'+(working?'bot working the order · updated '+esc(b.updated||'-'):'matched · waiting for full time')+(b.bet_id?' · bet '+esc(b.bet_id):'')+'</div></div>';
}
let d0={cfg:{}};
function fxRow(m,bets){
  const two=/^(2-0|0-2)$/.test(m.score), b=bets.find(x=>x.mid===m.mid), fin=m.phase==='finished';
  const hit=m.goals!=null&&m.goals>=4, pct=m.o25_p!=null?Math.round(m.o25_p*100):null;
  const st=m.phase==='half_time'?'<span class="st ht">HT</span>':(m.phase==='live'?'<span class="st live"><i></i>'+m.status+"'</span>":(fin?'<span class="st">FT</span>':'<span class="st">'+esc(m.status)+'</span>'));
  const [h,a]=(m.score||'').split('-');
  const sc=m.score?'<div class="sc">'+h+' - '+a+'</div>':'<div class="sc ns">v</div>';
  let pb; if(hit) pb='<div class="pb"><span class="chip hit">HIT · OVER 3.5</span></div>';
  else if(fin) pb='<div class="pb"><span class="chip miss">MISSED</span></div>';
  else pb='<div class="pb"><div class="pt"><i style="width:'+(pct||0)+'%"></i></div><span class="pv">'+(pct==null?'-':pct+'%')+'</span></div>';
  let note='', cls='bn';
  if(b){ if(b.decision==='BET'){ note='● bet · '+b.status; cls+=' on'; } else { note='skipped · '+b.note; } }
  else if(m.phase==='half_time'&&two){ note='2-0 at half-time · checking'; cls+=' wt'; }
  else if(m.phase==='live'&&two){ note='2-0 · waiting for half-time'; cls+=' wt'; }
  return '<div class="fx'+(two&&!fin?' hl':'')+'"><span class="lg">'+(LG[m.league]||m.league)+'</span>'+st+
    '<span class="tm h">'+esc(m.home)+'</span>'+sc+'<span class="tm">'+esc(m.away)+'</span>'+pb+'<span class="'+cls+'" title="'+esc(note)+'">'+esc(note)+'</span></div>';
}
async function tick(){
  let d; try{ d=await (await fetch('/ht20/state')).json(); }catch(e){ $('s_err').textContent='App not responding'; return; }
  d0=d; const s=d.state, c=d.cfg;
  $('s_mode').textContent=s.running?s.mode:'OFF'; $('s_dot').className='live-dot'+(s.running&&s.mode==='LIVE'?'':' off');
  $('s_poll').textContent=s.last_poll?('scanned '+s.last_poll+' · next '+(s.next_poll||'-')):'first scan running...';
  $('s_bal').textContent=s.balance==null?'-':money(s.balance);
  $('s_today').textContent=s.today_bets+' / '+c.max_bets_per_day; $('s_cap').textContent='flat £'+(+c.stake).toFixed(2)+' a bet';
  $('s_rule').innerHTML='<b>Rule</b> · 2-0 at half-time and Over 3.5 under '+f2(c.over_max)+' → back Under 3.5 · offer inside the spread during the break, take the best back at the restart if '+f2(c.under_min)+' or better · cancel on a goal';
  $('s_err').textContent=s.error||'';
  const working=d.bets.filter(b=>['offering','taking','starting'].includes(b.status)||(b.decision==='BET'&&+b.matched>0&&!b.result));
  const live=d.bets.filter(b=>['offering','taking','starting'].includes(b.status));
  $('s_work').textContent=working.length; $('s_worksub').textContent=live.length?(live.length+' on the exchange now'):(working.length?'matched, waiting for full time':'no orders on the exchange');
  $('c_orders').textContent=working.length;
  $('b_orders').innerHTML=working.length?'<div class="ogrid">'+working.map(card).join('')+'</div>':'<div class="empty">No working orders. The bot places one when a match is 2-0 at half-time with Over 3.5 under '+f2(c.over_max)+'.</div>';
  const fx=d.fixtures, grp={live:[],up:[],fin:[]};
  fx.forEach(m=>{ (m.phase==='live'||m.phase==='half_time'?grp.live:(m.phase==='finished'?grp.fin:grp.up)).push(m); });
  $('c_fix').textContent=fx.length;
  const sec=(t,a)=>a.length?'<div class="grp">'+t+' · '+a.length+'</div>'+a.map(m=>fxRow(m,d.bets)).join(''):'';
  $('b_fix').innerHTML=fx.length?'<div class="board">'+sec('In play',grp.live)+sec('Upcoming',grp.up)+sec('Finished',grp.fin)+'</div>'+
    '<div class="rule">Bars show the Betfair chance of Over 3.5 goals in the match (mid of back and lay), refreshed every 30 seconds in play.</div>'
    :'<div class="empty">No fixtures today in the four leagues'+(s.last_poll?'':' (first scan still running)')+'.</div>';
  const done=[...d.bets].reverse();
  let staked=0,pnl=0,n=0,w=0; done.forEach(b=>{ if(b.result&&+b.matched>0){ n++; staked+=+b.matched; pnl+=+b.pnl; if(b.result==='WON') w++; }});
  $('s_pnl').textContent=n?money(pnl):'-'; $('s_pnl').className='sb-v'+(n?(pnl>=0?' pos':' neg'):'');
  $('s_settled').textContent=n?(n+' settled'):'no settled bets yet';
  $('s_roi').textContent=n?((pnl/staked*100>=0?'+':'')+(pnl/staked*100).toFixed(1)+'%'):'-'; $('s_roi').className='sb-v'+(n?(pnl>=0?' pos':' neg'):'');
  $('s_won').textContent=n?(w+' won · '+(n-w)+' lost'):'';
  $('c_res').textContent=done.length;
  $('b_results').innerHTML=done.length?'<div class="board" style="overflow-x:auto"><table class="rt"><tr><th>Date</th><th>Match</th><th>League</th><th>HT</th><th>Decision</th><th class="n">Over 3.5</th><th class="n">Price</th><th class="n">Stake</th><th>FT</th><th>Result</th><th class="n">P/L</th><th>Note</th></tr>'+
    done.map(b=>{ const bet=b.decision==='BET', res=b.result, pl=res&&+b.matched>0?+b.pnl:null;
      const rp=!bet?'<span class="rp s">SKIP</span>':(res?'<span class="rp '+(res==='WON'?'w':'l')+'">'+res+'</span>':'<span class="rp p">PENDING</span>');
      return '<tr><td style="font-family:var(--mono);color:var(--muted)">'+esc(b.date)+'</td><td>'+esc(b.match)+'</td><td style="color:var(--muted)">'+(LG[b.league]||b.league)+'</td><td style="font-family:var(--mono)">'+esc(b.ht_score||'')+'</td>'+
        '<td>'+(bet?'Under 3.5':'<span style="color:var(--dim)">Skipped</span>')+'</td><td class="n">'+f2(b.over_back)+'</td><td class="n">'+f2(b.avg_price)+'</td><td class="n">'+(+b.matched>0?'£'+f2(b.matched):'-')+'</td>'+
        '<td style="font-family:var(--mono)">'+esc(b.ft_score||'-')+'</td><td>'+rp+'</td><td class="n '+(pl==null?'':(pl>=0?'pos':'neg'))+'">'+(pl==null?'-':money(pl))+'</td><td class="wrap" style="color:var(--muted);font-size:12px">'+esc(b.note||'')+'</td></tr>'; }).join('')+'</table></div>'
    :'<div class="empty">No 2-0 half-times yet. Every one is listed here, bets and skips, with the result once the match ends.</div>';
}
tick(); setInterval(tick,5000);
</script>"""


@app.route("/ht20")
def ht20_page():
    return render_template_string(PAGE, body=HT20_BODY, subtitle="2-0 half-time bot")


@app.route("/ht20/state")
def ht20_state():
    st = {k: v for k, v in ht20.STATE.items()}
    cfg = {k: v for k, v in ht20.CFG.items() if not k.startswith("_")}
    return jsonify({"state": st, "cfg": cfg, "bets": ht20.bets(), "fixtures": ht20.fixtures()})


@app.route("/icon.svg")
def icon():
    from flask import send_file
    return send_file(Path(__file__).with_name("icon.svg"), mimetype="image/svg+xml")


@app.route("/summary")
def summary():
    rows = [r for r in read_log() if r["final_goals"] != ""]
    h = [f'<h2>Settled reads: {len(rows)}</h2><p class="muted">Judge nothing before about 100 rated games. '
         'SE = standard error of the 2+ goals rate.</p><table><tr><th>Group</th><th>n</th><th>2+ goals rate</th><th>SE</th>'
         '<th>Model said</th><th>Price said</th><th>P&amp;L per £1 (bets only)</th></tr>']

    def line(name, rs):
        if not rs:
            return
        n = len(rs)
        hit = sum(r["result"] == "over" for r in rs) / n
        se = math.sqrt(hit * (1 - hit) / n)
        model_p = sum(float(r["model_p"]) for r in rs) / n
        priced = [r for r in rs if num(r["price"])]
        price_p = (sum(1 / float(r["price"]) for r in priced) / len(priced)) if priced else None
        under = lambda r: r.get("side") == "UNDER"
        side_px = lambda r: r.get("under_price") if under(r) else r["price"]
        bets = [r for r in rs if r["bet"] == "yes" and num(r.get("bet_price") or side_px(r))]
        bp = lambda r: float(r.get("bet_price") or side_px(r))   # matched price when the app placed it
        won = lambda r: r["result"] == ("under" if under(r) else "over")
        pnl = (sum(((bp(r) - 1) * (1 - model.COMMISSION)) if won(r) else -1 for r in bets) / len(bets)) if bets else None
        h.append(f"<tr><td>{name}</td><td>{n}</td><td>{hit*100:.1f}%</td><td>{se*100:.1f}</td><td>{model_p*100:.1f}%</td>"
                 f"<td>{'' if price_p is None else f'{price_p*100:.1f}%'}</td>"
                 f"<td>{'' if pnl is None else f'{pnl*100:+.1f}% ({len(bets)} bets)'}</td></tr>")

    line("All", rows)
    line("Value OVER", [r for r in rows if r.get("side") == "OVER"])
    line("Value UNDER", [r for r in rows if r.get("side") == "UNDER"])
    line("No value", [r for r in rows if not r.get("side")])
    for t in ("1", "2", "3"):
        line(f"Tempo {t}", [r for r in rows if r["tempo"] == t])
    line("Tempo not picked", [r for r in rows if r["tempo"] == ""])
    for k, v in model.CONFIG["leagues"].items():
        line(v["name"], [r for r in rows if r["league"] == k])
    h.append("</table>")
    return render_template_string(PAGE, body="".join(h))


BACKUP_SECONDS = 1800
BACKUP_FILES = ["reads_log.csv", "orders_log.csv", "ht20_bets.csv", "ht20_events.csv"]


def _backup_logs():
    """Commit + push the two log files to the PRIVATE logs repo (logs/ is its own git repo) if they changed."""
    import subprocess
    here = LOG_DIR
    if not (here / ".git").exists():
        return "logs/ is not a git repo: skipped"
    files = [f for f in BACKUP_FILES if (here / f).exists()]
    if not files:
        return "no logs yet"
    git = lambda *a: subprocess.run(["git", *a], cwd=here, capture_output=True, text=True, timeout=120)
    if not git("status", "--porcelain", "--", *files).stdout.strip():
        return "nothing new"
    git("add", "--", *files)
    r = git("commit", "-m", f"Log backup {datetime.now():%Y-%m-%d %H:%M}", "--", *files)
    if r.returncode != 0:
        return "commit failed: " + (r.stderr or r.stdout)[-200:]
    r = git("push", "-q")
    return "pushed" if r.returncode == 0 else "push failed: " + r.stderr[-200:]


def _backup_loop():
    while True:
        time.sleep(BACKUP_SECONDS)
        try:
            with LOG_LOCK:
                print("log backup:", _backup_logs(), flush=True)
        except Exception as e:
            print("log backup:", type(e).__name__, e, flush=True)


if __name__ == "__main__":
    threading.Thread(target=_result_loop, daemon=True).start()
    threading.Thread(target=_backup_loop, daemon=True).start()
    ht20.start()
    app.run(host="127.0.0.1", port=8060, debug=False)

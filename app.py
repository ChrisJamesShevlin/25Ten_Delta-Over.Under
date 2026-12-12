"""Half-time 0-0 reads: fair odds for Over 1.5 + a log of every read.

Run:  python3 app.py   then open http://127.0.0.1:8060
Local only. Places bets ONLY via the Offer button, and only when config orders.dry_run is false. Reads Flashscore pages (headless browser) and Betfair prices
(read-only calls) for the match you pick.
"""
import csv
import math
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, request, redirect, render_template_string, jsonify

import model
import fs_live
import bf_live
import orders
import weather

LOG = Path(__file__).parent / "reads_log.csv"
FIELDS = ["id", "logged_at", "mid", "league", "home", "away", "minute", "tempo", "reads", "pre_o25",
          "xg_total", "sot_total", "shots_total", "possession_home", "corners_total", "bookings_total",
          "xgot_total", "big_chances_total", "box_touches_total", "fouls_total", "errors_to_shot_total", "red_cards_total",
          "price", "model_p", "fair", "min_price", "check_price", "verdict", "bet", "stake",
          "notes", "final_goals", "result"]
STATS = [("xg_total", "First-half xG (both teams)"), ("sot_total", "Shots on target (both)"),
         ("shots_total", "Total shots (both)"), ("possession_home", "Home possession %"),
         ("corners_total", "Corners (both)"), ("bookings_total", "Bookings (both)"),
         ("xgot_total", "xG on target (both)"), ("big_chances_total", "Big chances (both)"),
         ("box_touches_total", "Touches in opp. box (both)"), ("fouls_total", "Fouls (both)"),
         ("errors_to_shot_total", "Errors leading to shot (both)"), ("red_cards_total", "Red cards (both)")]

app = Flask(__name__)

# ---- Flashscore fixtures + live watcher -------------------------------------
FIXTURES = {"loaded_at": None, "matches": [], "error": ""}
WATCH = {"mid": None, "league": None, "state": None, "updated": None, "error": "", "stop": False,
         "bf": None, "bf_error": "", "pre_o25": None, "markets": {},
         "weather": None, "weather_error": ""}
WEATHER_EVERY_SECONDS = 600
BF_POLL_SECONDS = 10
POLL_SECONDS = 60


def _watch_loop(mid):
    last_weather = 0
    while WATCH["mid"] == mid and not WATCH["stop"]:
        try:
            st = fs_live.match_state(mid)
            WATCH.update(state=st, updated=datetime.now().strftime("%H:%M:%S"), error="")
            if st.get("venue_town") and time.time() - last_weather > WEATHER_EVERY_SECONDS:
                try:
                    w = weather.for_venue(st["venue_town"])
                    WATCH.update(weather=w, weather_error="" if w else f'no location found for {st["venue_town"]}')
                except Exception as e:
                    WATCH.update(weather_error=f"{type(e).__name__}: {e}"[:150])
                last_weather = time.time()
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
                WATCH.update(bf=px, bf_error="", markets=markets)
            st = WATCH.get("state") or {}
            m2 = st.get("minute_2h")
            if st.get("phase") == "finished" or (m2 is not None and m2 > model.CONFIG["max_minute"] + 2):
                break
        except Exception as e:
            WATCH.update(bf_error=f"{type(e).__name__}: {e}"[:200])
        time.sleep(BF_POLL_SECONDS)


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
                     bf=None, bf_error="", pre_o25=None, markets={}, weather=None, weather_error="")
        threading.Thread(target=_watch_loop, args=(mid,), daemon=True).start()
        threading.Thread(target=_betfair_loop, args=(mid, match["home"], match["away"]), daemon=True).start()
    return redirect("/")


@app.post("/unwatch")
def unwatch():
    WATCH.update(mid=None, state=None, stop=True)
    return redirect("/")


@app.get("/state")
def state():
    out = {k: WATCH[k] for k in ("mid", "league", "state", "updated", "error", "bf", "bf_error", "pre_o25", "weather", "weather_error")}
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
    o15 = (WATCH.get("bf") or {}).get("OVER_UNDER_15") or {}
    st = WATCH.get("state") or {}
    minute = st.get("minute_2h") or 0
    res = model.evaluate(data["league"], minute, num(data["tempo"], int) or 2, data["reads"],
                         o15.get("back"), num(data["pre_o25"]), num(data.get("red_cards_total")) or 0)
    if res["verdict"] == "NO BET":
        return jsonify({"ok": False, "msg": "verdict is NO BET: " + "; ".join(res["reasons"])})
    if st.get("score") not in (None, "", "0-0") or st.get("phase") in ("first_half", "not_started"):
        return jsonify({"ok": False, "msg": "only at half-time or early 2nd half, with the score 0-0"})
    inputs = {"league": data["league"], "tempo": num(data["tempo"], int) or 2, "reads": data["reads"],
              "pre_o25": num(data["pre_o25"]), "red_cards": num(data.get("red_cards_total")) or 0}
    stake = num(request.form.get("order_stake"))
    if stake is None:
        return jsonify({"ok": False, "msg": "enter a stake"})
    ok, msg = orders.start(mid, f'{data["home"]} v {data["away"]}', WATCH.get("markets") or {}, inputs,
                           lambda: WATCH.get("state") if WATCH["mid"] == mid else {"phase": "finished"}, stake)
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
    keep = ("verdict", "reasons", "p", "fair", "min_price", "check_price", "lam", "dist", "p_over05", "edge_pp", "ev_pct", "price")
    return jsonify({k: res.get(k) for k in keep})


def read_log():
    if not LOG.exists():
        return []
    with LOG.open() as f:
        return list(csv.DictReader(f))


def write_log(rows):
    with LOG.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def num(v, cast=float):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>HT 0-0 reads</title>
<style>
body{font-family:system-ui,sans-serif;background:#111;color:#ddd;max-width:1000px;margin:20px auto;padding:0 16px}
a{color:#4fd1c5} h1{font-size:22px} h2{font-size:17px;margin-top:28px}
.card{background:#1c1c1c;border:1px solid #333;border-radius:8px;padding:14px 18px;margin:12px 0}
label{display:block;margin:6px 0 2px;color:#aaa;font-size:13px}
input,select{background:#222;color:#eee;border:1px solid #444;border-radius:4px;padding:6px;width:100%;box-sizing:border-box}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.checks label{display:flex;gap:8px;align-items:center;color:#ddd;font-size:14px}
.checks input{width:auto}
button{background:#2b6cb0;color:#fff;border:0;border-radius:4px;padding:9px 16px;margin:12px 8px 0 0;cursor:pointer}
button.save{background:#2f855a}
.big{font-size:30px;font-weight:700}
.bet{color:#68d391} .nobet{color:#fc8181} .muted{color:#888;font-size:13px}
table{border-collapse:collapse;width:100%;font-size:13px} td,th{border-bottom:1px solid #333;padding:5px;text-align:left}
.warn{color:#f6ad55}
</style></head><body>
<h1>Half-time 0-0: Over 1.5</h1>
<p><a href="/">New read</a> · <a href="/results">Enter results</a> · <a href="/summary">Summary</a></p>
{{ body|safe }}
</body></html>"""


def form_html(f, res):
    cfg = model.CONFIG
    sel = lambda k, v: "selected" if f.get(k) == v else ""
    h = ['<div class="card"><form method="post" action="/fixtures" style="display:inline">'
         f'<button>Load today\'s fixtures</button></form>'
         f'<span class="muted"> {("loaded " + FIXTURES["loaded_at"]) if FIXTURES["loaded_at"] else "not loaded"} {FIXTURES["error"]}</span>']
    if FIXTURES["matches"]:
        h.append('<form method="post" action="/watch"><label>Match you are watching</label><select name="mid">' + "".join(
            f'<option value="{m["mid"]}" {"selected" if m["mid"] == WATCH["mid"] else ""}>'
            f'{cfg["leagues"][m["league"]]["name"]}: {m["home"]} v {m["away"]} ({m["status"]} {m["score"]})</option>'
            for m in FIXTURES["matches"]) + '</select><button>Watch this match</button></form>')
    if WATCH["mid"]:
        h.append('<div id="live" class="muted">Watching... first update in a few seconds</div>'
                 '<div id="bfline" class="muted" style="margin-top:6px">Betfair: loading...</div>'
                 '<div id="wxline" class="muted" style="margin-top:6px">Weather: waiting for the venue...</div>'
                 '<div id="verdict" class="card" style="margin-top:10px">Live verdict appears here</div>'
                 f'<div class="card"><div class="grid"><div><label>Stake £ (min £1, max £{orders.OCFG["max_stake"]:.0f})</label>'
                 f'<input id="stakebox" type="number" step="0.5" min="1" max="{orders.OCFG["max_stake"]}" value="{orders.OCFG["stake"]:.2f}"></div></div>'
                 '<button type="button" id="offerbtn" disabled onclick="offer()">Offer bet</button>'
                 '<button type="button" onclick="cancelOrder()" style="background:#9b2c2c">Cancel order</button>'
                 '<div id="orderline" class="muted">No order.</div></div>'
                 '<form method="post" action="/unwatch"><button>Stop watching</button></form>')
    h.append('</div>')
    h.append(f'<form method="post" action="/"><input type="hidden" name="mid" value="{f.get("mid") or WATCH["mid"] or ""}"><div class="card"><div class="grid">')
    h.append('<div><label>League</label><select name="league">' + "".join(
        f'<option value="{k}" {sel("league", k)}>{v["name"]}</option>' for k, v in cfg["leagues"].items()) + "</select></div>")
    h.append(f'<div><label>Home team</label><input name="home" value="{f.get("home","")}"></div>')
    h.append(f'<div><label>Away team</label><input name="away" value="{f.get("away","")}"></div>')
    h.append(f'<div><label>Minutes into 2nd half (0 = restart)</label><input name="minute" type="number" min="0" max="45" value="{f.get("minute","0")}"></div>')
    h.append('<div><label>Tempo</label><select name="tempo">' + "".join(
        f'<option value="{k}" {sel("tempo", k)}>{v["label"]}</option>' for k, v in cfg["tempo"].items()) + "</select></div>")
    h.append(f'<div><label>Pre-match Over 2.5 price (optional)</label><input name="pre_o25" type="number" step="0.01" value="{f.get("pre_o25","")}"></div>')
    h.append(f'<div><label>Over 1.5 price on offer</label><input name="price" type="number" step="0.01" value="{f.get("price","")}"></div>')
    h.append('</div><label style="margin-top:12px">Your reads: what Flashscore can\'t see</label><div class="grid">')
    chosen = set(f.get("reads", []))
    for g in cfg["read_groups"]:
        opts = "".join(
            f'<option value="{g["key"]}:{o["key"]}" {"selected" if g["key"] + ":" + o["key"] in chosen else ""}>'
            f'{o["label"]}{"" if o["mult"] != 1.0 or i == 0 else " (logged only)"}</option>'
            for i, o in enumerate(g["options"]))
        h.append(f'<div><label>{g["label"]}</label><select name="reads">{opts}</select></div>')
    h.append('</div><label style="margin-top:12px">First-half stats from Flashscore (filled automatically; only red cards affect the price for now)</label><div class="grid">')
    for k, lab in STATS:
        h.append(f'<div><label>{lab}</label><input name="{k}" type="number" step="0.01" value="{f.get(k,"")}"></div>')
    h.append(f'</div><label>Notes</label><input name="notes" value="{f.get("notes","")}">')
    h.append('<button name="action" value="calc">Calculate</button></div>')

    if res:
        cls = "nobet" if res["verdict"] == "NO BET" else "bet"
        h.append('<div class="card">')
        h.append(f'<div class="big {cls}">{res["verdict"]}</div>')
        if res["reasons"]:
            h.append('<div class="muted">' + "; ".join(res["reasons"]) + "</div>")
        h.append(f'<p>Model chance of 2+ more goals: <b>{res["p"]*100:.1f}%</b> · fair odds <b>{res["fair"]:.2f}</b> · '
                 f'minimum price to take <b>{res["min_price"]:.2f}</b></p>')
        h.append(f'<p class="muted">Average read for this game ({res["league"]}, {res["start_source"]}) at this minute: {res["base_now"]*100:.1f}% '
                 f'(break-even {res["check_price"]:.2f}). Over 0.5 chance on the same read: {res["p_over05"]*100:.1f}% '
                 f'(fair {1/res["p_over05"]:.2f}).</p>')
        d = res["dist"]
        h.append(f'<p>Poisson: expected goals for the rest of the match <b>{res["lam"]:.2f}</b> · '
                 f'0 goals {d[0]*100:.0f}%, 1 goal {d[1]*100:.0f}%, 2 goals {d[2]*100:.0f}%, 3+ {d[3]*100:.0f}% · '
                 f'fair Over 0.5 <b>{1/res["p_over05"]:.2f}</b>, Over 1.5 <b>{res["fair"]:.2f}</b>, Over 2.5 <b>{1/d[3]:.2f}</b></p>')
        if res["price"] is not None:
            h.append(f'<p>At {res["price"]:.2f}: edge {res["edge_pp"]:+.1f} points, expected return {res["ev_pct"]:+.1f}% per £1 '
                     f'<span class="muted">(only true if the read adjustments are right)</span></p>')
            if res["above_check"]:
                h.append('<p class="warn">Price is longer than the break-even for an average read of this game. The market rates it '
                         'below that: bet only if your stats clearly back the read.</p>')
        h.append('<p class="muted">Applied: ' + ", ".join(f"{l} ×{m:.2f}" for l, m in res["applied"]) +
                 '. Tempo and read multipliers are provisional guesses until refitted from your log.</p>')
        h.append('<div class="grid"><div><label>Did you bet?</label><select name="bet">'
                 '<option value="no">No</option><option value="yes">Yes</option></select></div>'
                 '<div><label>Stake £</label><input name="stake" type="number" step="0.01"></div></div>')
        h.append('<button class="save" name="action" value="save">Save to log</button></div>')
    h.append("</form>")
    if WATCH["mid"]:
        h.append(LIVE_JS)
    return "".join(h)


# Fills league, teams, minute and stat boxes from the watcher. Never touches your reads, tempo or prices.
LIVE_JS = """<script>
async function poll(){
  try{
    const r=await fetch('/state'); const d=await r.json(); const s=d.state; const el=document.getElementById('live');
    if(!el) return;
    if(!s){ el.textContent='Watching... '+(d.error||'waiting for first update'); return; }
    const ht00 = s.phase!=='first_half' && s.phase!=='not_started' && s.score==='0-0';
    el.innerHTML='<b>'+s.home+' v '+s.away+'</b> &nbsp; '+(s.score||'')+' &nbsp; '+(s.status||'')+
      ' &nbsp; <span>updated '+d.updated+'</span>'+(d.error?' <span class=warn>'+d.error+'</span>':'')+
      (s.phase==='half_time'?' <b class=bet>HALF-TIME: add your reads and price, then Calculate</b>':'')+
      (s.phase==='half_time' && s.score!=='0-0'?' <span class=warn>(not 0-0: outside this model)</span>':'');
    const set=(n,v)=>{const i=document.querySelector('[name='+n+']'); if(i && v!==undefined && v!==null) i.value=v;};
    set('home',s.home); set('away',s.away); set('league',d.league);
    if(s.minute_2h!==null) set('minute',s.minute_2h);
    for(const [k,v] of Object.entries(s.stats||{})) set(k,v);
    const o15=(d.bf||{}).OVER_UNDER_15;
    if(d.pre_o25) set('pre_o25',d.pre_o25);
    if(o15 && o15.back) set('price',o15.back);
    const bfl=document.getElementById('bfline');
    if(bfl) bfl.innerHTML = o15 ? ('Betfair Over 1.5: <b>back '+o15.back+'</b> (£'+o15.back_size+' available) / lay '+o15.lay+
        ' · last '+o15.ltp+' · matched £'+o15.matched+(o15.inplay?' · IN PLAY':' · pre-match')+
        (d.pre_o25?' · pre-match Over 2.5 (mid) '+d.pre_o25:'')) : ('Betfair: '+(d.bf_error||'loading...'));
    const ob=document.getElementById('offerbtn'); if(ob) ob.textContent='Offer bet ('+d.order_mode+')';
    const ol=document.getElementById('orderline'); const o=d.order;
    if(ol) ol.innerHTML = o ? ('<b>'+o.mode+'</b> · '+o.status+(o.price?' · our price '+o.price:'')+(o.min_price?' · floor '+o.min_price:'')+
        ' · matched £'+(o.matched||0).toFixed(2)+' of £'+o.stake.toFixed(2)+(o.note?' · '+o.note:'')) : 'No order.';
    const w=d.weather; const wx=document.getElementById('wxline');
    if(wx) wx.innerHTML = w ? ('Weather at '+((s&&s.venue)||'')+' ('+w.town+', '+w.at+'): '+w.temp_c+'°C · rain now '+w.rain_now_mm+
        'mm, 3h '+w.rain_3h_mm+'mm, 24h '+w.rain_24h_mm+'mm · wind '+w.wind_kmh+' km/h, gusts '+w.gust_kmh+
        ' → suggests <b>'+w.suggest+'</b> ('+w.why+')'+(weatherTouched?' · <span class=warn>you set the dropdown yourself, not overwritten</span>':'')) :
        ('Weather: '+(d.weather_error||'waiting for the venue...'));
    const wsel=[...document.querySelectorAll('select[name=reads]')].find(x=>x.options[0].value.startsWith('weather:'));
    if(w && wsel && !weatherTouched) wsel.value='weather:'+w.suggest;
    await liveCalc();
  }catch(e){}
}
let weatherTouched=false;
document.addEventListener('change',e=>{ if(e.isTrusted && e.target.name==='reads' && e.target.value.startsWith('weather:')) weatherTouched=true; });
async function liveCalc(){
  const f=document.querySelector('form[action="/"]'); const box=document.getElementById('verdict'); if(!f||!box) return;
  const r=await fetch('/calc',{method:'POST',body:new FormData(f)}); const v=await r.json(); if(v.error) return;
  const d=v.dist||[0,0,0,0];
  const ob=document.getElementById('offerbtn'); if(ob) ob.disabled = v.verdict==='NO BET';
  box.innerHTML='<span class="big '+(v.verdict==='NO BET'?'nobet':'bet')+'">'+v.verdict+'</span> '+
    (v.reasons&&v.reasons.length?'<span class=muted>'+v.reasons.join('; ')+'</span>':'')+
    '<br>Our Over 1.5: '+(v.p*100).toFixed(1)+'% · fair <b>'+v.fair.toFixed(2)+'</b> · minimum to take <b>'+v.min_price.toFixed(2)+'</b>'+
    (v.price?' · Betfair back <b>'+v.price.toFixed(2)+'</b> · edge '+v.edge_pp.toFixed(1)+' pts':'')+
    '<br><span class=muted>Expected goals rest of match '+v.lam.toFixed(2)+' · 0/1/2/3+: '+d.map(x=>(x*100).toFixed(0)+'%').join(' / ')+
    ' · fair O0.5 '+(1/v.p_over05).toFixed(2)+' · O2.5 '+(1/d[3]).toFixed(2)+'</span>';
}
async function offer(){
  const f=document.querySelector('form[action="/"]');
  const stk=document.getElementById('stakebox').value;
  if(!confirm(document.getElementById('offerbtn').textContent+': offer £'+stk+' on Over 1.5?')) return;
  const fd=new FormData(f); fd.append('order_stake',document.getElementById('stakebox').value);
  const r=await fetch('/order',{method:'POST',body:fd}); const v=await r.json();
  document.getElementById('orderline').textContent=(v.ok?'Order started: ':'Not placed: ')+v.msg; poll();
}
async function cancelOrder(){ await fetch('/order/cancel',{method:'POST'}); poll(); }
document.addEventListener('change',e=>{ if(e.target.closest('form[action="/"]')) liveCalc(); });
poll(); setInterval(poll,10000);
</script>"""


def parse_form():
    f = request.form
    data = {k: f.get(k, "") for k in ["mid", "league", "home", "away", "minute", "tempo", "price", "pre_o25", "notes", "bet", "stake"] + [s for s, _ in STATS]}
    data["reads"] = f.getlist("reads")
    res = model.evaluate(data["league"], num(data["minute"], int) or 0, num(data["tempo"], int) or 2,
                         data["reads"], num(data["price"]), num(data["pre_o25"]),
                         num(data.get("red_cards_total")) or 0)
    return data, res


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "GET":
        return render_template_string(PAGE, body=form_html({"league": "E3", "tempo": "3", "minute": "0"}, None))
    data, res = parse_form()
    if request.form.get("action") == "save":
        rows = read_log()
        rows.append({
            "id": str(max([int(r["id"]) for r in rows] or [0]) + 1),
            "logged_at": datetime.now().isoformat(timespec="seconds"),
            "mid": data["mid"],
            "league": data["league"], "home": data["home"], "away": data["away"],
            "minute": data["minute"], "tempo": data["tempo"], "reads": "|".join(data["reads"]), "pre_o25": data["pre_o25"],
            **{s: data[s] for s, _ in STATS},
            "price": data["price"], "model_p": f'{res["p"]:.4f}', "fair": f'{res["fair"]:.2f}',
            "min_price": f'{res["min_price"]:.2f}', "check_price": f'{res["check_price"]:.2f}',
            "verdict": res["verdict"], "bet": data["bet"], "stake": data["stake"],
            "notes": data["notes"], "final_goals": "", "result": "",
        })
        write_log(rows)
        return redirect("/results")
    return render_template_string(PAGE, body=form_html(data, res))


@app.route("/results", methods=["GET", "POST"])
def results():
    rows = read_log()
    if request.method == "POST":
        for r in rows:
            v = request.form.get(f"fg_{r['id']}", "").strip()
            if v != "":
                r["final_goals"] = v
                r["result"] = "over" if int(v) >= 2 else "under"
        write_log(rows)
        return redirect("/results")
    open_rows = [r for r in rows if r["final_goals"] == ""]
    h = ['<h2>Enter final total goals (match was 0-0 at HT)</h2><form method="post"><table>'
         '<tr><th>#</th><th>Logged</th><th>Match</th><th>Tempo</th><th>Price</th><th>Min</th><th>Verdict</th><th>Bet</th><th>Final goals</th></tr>']
    for r in open_rows:
        h.append(f'<tr><td>{r["id"]}</td><td>{r["logged_at"][:16]}</td><td>{r["home"]} v {r["away"]}</td><td>{r["tempo"]}</td>'
                 f'<td>{r["price"]}</td><td>{r["min_price"]}</td><td>{r["verdict"]}</td><td>{r["bet"]}</td>'
                 f'<td><input name="fg_{r["id"]}" type="number" min="0" style="width:70px"></td></tr>')
    h.append("</table>")
    h.append('<button>Save results</button>' if open_rows else '<p class="muted">Nothing waiting for a result.</p>')
    h.append("</form>")
    return render_template_string(PAGE, body="".join(h))


@app.route("/summary")
def summary():
    rows = [r for r in read_log() if r["final_goals"] != ""]
    h = [f'<h2>Settled reads: {len(rows)}</h2><p class="muted">Judge nothing before about 100 tempo-3 games. '
         'SE = standard error of the hit rate.</p><table><tr><th>Group</th><th>n</th><th>Hit rate</th><th>SE</th>'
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
        bets = [r for r in rs if r["bet"] == "yes" and num(r["price"])]
        pnl = (sum(((float(r["price"]) - 1) * (1 - model.COMMISSION)) if r["result"] == "over" else -1 for r in bets) / len(bets)) if bets else None
        h.append(f"<tr><td>{name}</td><td>{n}</td><td>{hit*100:.1f}%</td><td>{se*100:.1f}</td><td>{model_p*100:.1f}%</td>"
                 f"<td>{'' if price_p is None else f'{price_p*100:.1f}%'}</td>"
                 f"<td>{'' if pnl is None else f'{pnl*100:+.1f}% ({len(bets)} bets)'}</td></tr>")

    line("All", rows)
    for t in ("1", "2", "3"):
        line(f"Tempo {t}", [r for r in rows if r["tempo"] == t])
    for k, v in model.CONFIG["leagues"].items():
        line(v["name"], [r for r in rows if r["league"] == k])
    h.append("</table>")
    return render_template_string(PAGE, body="".join(h))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8060, debug=False)

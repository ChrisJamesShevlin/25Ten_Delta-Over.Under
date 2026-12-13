"""Half-time model: chance of 2+ MORE goals in the second half (Over [HT goals + 1.5]).

Works at HT 0-0, 1-0, 2-0, 1-1, 2-1, 3-0 (scores as winner-loser; config supported_states).

Measured: league base rates, the pre-match Over 2.5 fit, the first-half stat weights
(fit_stats.py) and the clock maths. Every read adjustment in config.json is a
PROVISIONAL guess until it is refitted from the user's own log.

Method (plain Poisson; tested 2026-12-12 against zero-inflated Poisson on 4,240 HT 0-0
games: ZIP found 0% extra zeros, Poisson fits each goal count within ~1 point): the league base rate P(2+ second-half goals | 0-0 at HT) is turned
into a Poisson goal rate for the second half. Read adjustments multiply that
rate, the clock scales it by the time left, and the result is turned back
into a probability.
"""
import json
import math
from pathlib import Path

CONFIG = json.loads((Path(__file__).parent / "config.json").read_text())
COMMISSION = CONFIG["commission"]
HALF_MINUTES = 45  # matches the brackets agreed in chat (slightly conservative)


def p_two_plus(rate):
    return 1 - math.exp(-rate) * (1 + rate)


def p_one_plus(rate):
    return 1 - math.exp(-rate)


def rate_from_p2(p):
    lo, hi = 0.001, 10.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if p_two_plus(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def break_even(p):
    """Lowest back price that breaks even after commission."""
    return 1 + (1 - p) / (p * (1 - COMMISSION))


def norm_state(score):
    """'0-1' -> '1-0' (winner-loser); '' / None -> '0-0'."""
    try:
        a, b = (int(x) for x in str(score).split("-"))
    except (ValueError, AttributeError):
        return "0-0"
    return f"{max(a, b)}-{min(a, b)}"


def line_for(state):
    """Over/Under line for 2+ more goals at this HT score, e.g. '1-0' -> 2.5."""
    a, b = (int(x) for x in state.split("-"))
    return a + b + 1.5


def start_p2(league, pre_o25=None, state="0-0"):
    """Chance of 2+ more second-half goals at the restart for an average read.
    Uses the pre-match Over 2.5 price when given (measured fit), else the league base rate; both shifted by HT score."""
    fit = CONFIG["pre_match_o25"]
    if not pre_o25 or pre_o25 <= 1.01:
        p0 = CONFIG["leagues"][league]["p2"]
        z = math.log(p0 / (1 - p0)) + fit["state_offsets_no_o25"].get(state, 0.0)
        return 1 / (1 + math.exp(-z)), "league average"
    q = min(max(1 / pre_o25, 0.15), 0.90)
    z = fit["intercepts"][league] + fit["slope"] * math.log(q / (1 - q)) + fit["state_offsets"].get(state, 0.0)
    return 1 / (1 + math.exp(-z)), f"pre-match Over 2.5 at {pre_o25:.2f}"


def stat_features(stats):
    """Live/form stats with _home/_away keys -> the model's stat features (None when not available)."""
    if not stats:
        return {}
    g = lambda k: stats.get(k)
    def tot(stem):
        h, a = g(stem + "_home"), g(stem + "_away")
        return None if h in (None, "") or a in (None, "") else float(h) + float(a)
    def gap(stem):
        h, a = g(stem + "_home"), g(stem + "_away")
        return None if h in (None, "") or a in (None, "") else abs(float(h) - float(a))
    return {"xg": tot("xg"), "shots": tot("shots"), "sot": tot("sot"), "corners": tot("corners"),
            "box": tot("box_touches"), "bigch": tot("big_chances"), "fouls": tot("fouls"),
            "poss_gap": gap("possession"), "xg_gap": gap("xg"), "xgot": tot("xgot"),
            "yc": tot("yellow_cards"), "err": tot("errors_to_shot")}


def stats_shift(stats):
    """Logit shift from the first-half stats (measured weights in config first_half_stats), plus per-stat detail."""
    cfg = CONFIG.get("first_half_stats", {}).get("weights", {})
    feats = stat_features(stats)
    total, detail = 0.0, []
    for k, w in cfg.items():
        v = feats.get(k)
        if v is None:
            continue
        c = w["weight_per_sd"] * (v - w["mean"]) / w["sd"]
        total += c
        detail.append((w["label"], v, c))
    cap = CONFIG.get("first_half_stats", {}).get("max_shift")
    if cap is not None and abs(total) > cap:
        detail.append((f"cap applied ({total:+.3f} -> {max(min(total, cap), -cap):+.3f})", None, 0.0))
        total = max(min(total, cap), -cap)
    return total, detail


READ_OPTIONS = {f'{g["key"]}:{o["key"]}': (f'{g["label"]}: {o["label"]}', o["mult"])
                for g in CONFIG["read_groups"] for o in g["options"]}


def _logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sigmoid(z):
    return 1 / (1 + math.exp(-z))


def ratings_from_reads(reads):
    """'rating:att_home=4' entries in the reads list -> {'att_home': 4}."""
    out = {}
    for r in reads or []:
        if r.startswith("rating:") and "=" in r:
            k, v = r[7:].split("=", 1)
            try:
                v = int(v)
            except ValueError:
                continue
            if 1 <= v <= 5:
                out[k] = v
    return out


def evaluate(league, minute, tempo, reads, price=None, pre_o25=None, red_cards=0, stats=None, lay=None, state="0-0",
             under_price=None, under_lay=None):
    """league: key in CONFIG['leagues']; minute: minutes into the 2nd half (0 = restart);
    tempo: 1-3; reads: list of "group:option" keys (see config read_groups); price: Over 1.5 price on offer;
    pre_o25: pre-match Over 2.5 price (optional)."""
    lg = CONFIG["leagues"][league]
    state = norm_state(state)
    p2_start, start_source = start_p2(league, pre_o25, state)
    # first-half stats: measured weights, applied to the starting chance (outside the read cap)
    shift, stat_detail = stats_shift(stats)
    applied = []
    if stat_detail:
        z = math.log(p2_start / (1 - p2_start)) + shift
        p2_stats = 1 / (1 + math.exp(-z))
        applied.append(("First-half stats", rate_from_p2(p2_stats) / rate_from_p2(p2_start)))
        p2_start = p2_stats
    p2_neutral = start_p2(league, pre_o25, state)[0]   # same match, no stats/tempo/reads: the "average read"
    base_rate = rate_from_p2(p2_start)

    signals = []         # YOUR inputs pointing to goals (stats/red cards never count: the market sees them)
    signals_under = []   # YOUR inputs pointing to a quiet 2nd half (fewer than 2 more goals)
    theme = lambda key: CONFIG["themes"]["map"].get(key, key)
    if tempo >= 3:
        signals.append((theme("tempo"), CONFIG["tempo"][str(tempo)]["label"]))
    elif tempo <= 1:
        signals_under.append((theme("tempo"), CONFIG["tempo"][str(tempo)]["label"]))
    mult = CONFIG["tempo"][str(tempo)]["mult"]
    applied.append((CONFIG["tempo"][str(tempo)]["label"], CONFIG["tempo"][str(tempo)]["mult"]))
    for k in reads:
        if k not in READ_OPTIONS:
            continue
        label, m = READ_OPTIONS[k]
        if m != 1.0:
            mult *= m
            applied.append((label, m))
        if m > 1.0:
            signals.append((theme(k.split(":")[0]), label))
        elif m < 1.0:
            signals_under.append((theme(k.split(":")[0]), label))
    rt = ratings_from_reads(reads)
    if rt:
        rc = CONFIG["ratings"]
        g = lambda k: rt.get(k, 3)
        threat = (g("att_home") - g("def_away")) + (g("att_away") - g("def_home"))
        gap = abs(g("mid_home") - g("mid_away"))
        if threat >= CONFIG["anchor"].get("ratings_signal_threat", 2):
            signals.append((theme("ratings"), f"team ratings (goal threat {threat:+d})"))
        elif threat <= -CONFIG["anchor"].get("ratings_signal_threat", 2):
            signals_under.append((theme("ratings"), f"team ratings (goal threat {threat:+d})"))
        m = math.exp(rc["per_threat_point"] * threat + rc["per_midfield_gap_point"] * gap)
        if m != 1.0:
            mult *= m
            applied.append((f"Your ratings (goal threat {threat:+d}, midfield gap {gap})", m))
    if red_cards:
        m = CONFIG["auto_adjustments"]["red_card"]
        mult *= m
        applied.append(("Red card (Flashscore)", m))
    capped = min(max(mult, CONFIG["read_mult_min"]), CONFIG["read_mult_max"])
    if capped != mult:
        applied.append((f"cap applied ({mult:.2f} -> {capped:.2f})", capped / mult))
        mult = capped

    left = max(HALF_MINUTES - minute, 0) / HALF_MINUTES
    rate = base_rate * mult * left
    p = p_two_plus(rate)
    base_now = p_two_plus(base_rate * left)
    p_neutral = p_two_plus(rate_from_p2(p2_neutral) * left)

    # ANCHOR on the Betfair price (the HT market is right on average: n=754, 41.6% implied vs 41.8% actual).
    # Our thesis (stats + tempo + reads + red cards) = how far our model moves from the same match with an
    # average read, in log-odds, capped so it nudges the market rather than replaces it.
    anc = CONFIG.get("anchor", {})
    thesis = anc.get("thesis_weight", 1.0) * (_logit(p) - _logit(p_neutral))
    cap = anc.get("max_total_shift", 0.25)
    thesis_capped = max(min(thesis, cap), -cap)
    market_p = None
    if anc.get("use_market", True) and price and price > 1.01:
        market_p = (1 / price + 1 / lay) / 2 if lay and lay > 1.01 else 1 / price
        p = _sigmoid(_logit(market_p) + thesis_capped)
        rate = rate_from_p2(p)
        if thesis_capped != thesis:
            applied.append((f"thesis cap ({thesis:+.2f} -> {thesis_capped:+.2f} log-odds)", 1.0))

    out = {
        "league": lg["name"],
        "base_p": p2_start,
        "start_source": start_source,
        "base_now": base_now,
        "check_price": break_even(base_now),   # break-even for an average 0-0 at this minute
        "p": p,
        "fair": 1 / p if p > 0 else float("inf"),
        "min_price": break_even(p) if p > 0 else float("inf"),
        "p_over05": p_one_plus(rate),
        "lam": rate,   # expected goals for the rest of the match (Poisson)
        "dist": [math.exp(-rate), rate * math.exp(-rate), rate ** 2 / 2 * math.exp(-rate),
                 1 - math.exp(-rate) * (1 + rate + rate ** 2 / 2)],   # P(0), P(1), P(2), P(3+)
        "applied": applied,
        "state": state,
        "line": line_for(state),
        "market_p": market_p,
        "thesis_pts": (p - market_p) * 100 if market_p is not None else (p - p_neutral) * 100,
        "anchor": "Betfair" if market_p is not None else "model (no Betfair price)",
        "stat_detail": [(lab, None if v is None else round(v, 2), round(c, 4)) for lab, v, c in stat_detail],
        "price": price,
        "signals": [f"{t}: {lab}" for t, lab in signals],
        "themes": sorted({t for t, _ in signals}),
        "signals_under": [f"{t}: {lab}" for t, lab in signals_under],
        "themes_under": sorted({t for t, _ in signals_under}),
    }

    reasons = []
    if minute > CONFIG["max_minute"]:
        reasons.append(f"more than {CONFIG['max_minute']} min after the restart")
    if state not in CONFIG.get("supported_states", ["0-0"]):
        reasons.append(f"half-time score {state} is not covered")
    need_sig = CONFIG.get("anchor", {}).get("min_signals", 1)
    need = CONFIG.get("anchor", {}).get("min_thesis_pts", 2.0)
    pts = out["thesis_pts"]
    vs = "the market" if out["market_p"] is not None else "an average read"
    # Three outcomes: value OVER, value UNDER, or no value. Same rules both ways (2 themes + the points line).
    side = None
    if not reasons and not out["themes"] and not out["themes_under"]:
        reasons.append("no signals from your reads either way; a bet needs signals from at least "
                       f"{need_sig} different themes")
    if not reasons:
        if pts >= 0:
            th = out["themes"]
            if len(th) < need_sig:
                reasons.append(f"your goal signals cover {len(th)} theme{'' if len(th) == 1 else 's'}"
                               f"{' (' + ', '.join(th) + ')' if th else ''}; a bet needs signals from at least {need_sig} different themes")
            elif pts < need:
                reasons.append(f"our chance is {pts:+.1f} pts vs {vs}; an Over bet needs at least +{need:.0f} pts")
            else:
                side = "OVER"
        else:
            th = out["themes_under"]
            if len(th) < need_sig:
                reasons.append(f"your quiet-game signals cover {len(th)} theme{'' if len(th) == 1 else 's'}"
                               f"{' (' + ', '.join(th) + ')' if th else ''}; an Under bet needs signals from at least {need_sig} different themes")
            elif -pts < need:
                reasons.append(f"our chance is {pts:+.1f} pts vs {vs}; an Under bet needs at least -{need:.0f} pts")
            else:
                side = "UNDER"
    # Market lean rule (Option A): only bet against the market's lean, read off the Over back price.
    ln = CONFIG.get("lean", {})
    out["lean"] = None
    if ln.get("enabled"):
        lo, hi = ln.get("goals_below", 2.0), ln.get("quiet_from", 2.4)
        if price and price > 1.01:
            out["lean"] = "GOALS" if price < lo else ("QUIET" if price >= hi else "NONE")
        if side and not reasons:
            if out["lean"] is None:
                reasons.append("no Betfair Over price, so the market's lean is unknown")
            elif out["lean"] == "NONE":
                reasons.append(f"market has no clear lean (Over {price:.2f}, between {lo:.2f} and {hi:.2f})")
            elif out["lean"] == "GOALS" and side == "OVER":
                reasons.append(f"market already expects goals (Over {price:.2f}, below {lo:.2f}): only an Under bet is allowed")
            elif out["lean"] == "QUIET" and side == "UNDER":
                reasons.append(f"market already expects a quiet half (Over {price:.2f}, {hi:.2f} or more): only an Over bet is allowed")
            if reasons:
                side = None
    out["side"] = side
    out["min_price_over"] = out["min_price"]
    q = 1 - p
    out["min_price_under"] = break_even(q) if q > 0 else float("inf")
    if side == "UNDER":
        out["min_price"] = out["min_price_under"]
        price = under_price
    out["side_price"] = price
    lab = "Under" if side == "UNDER" else "Over"
    # We OFFER our own price (resting order), so a market price below our minimum
    # is not a reason to skip: it just means the offer has to wait for a layer.
    if reasons:
        verdict = "NO BET"
    elif price is not None and price >= out["min_price"]:
        verdict = "TAKE"      # market already at/above our minimum: likely to match
        reasons = [f"{lab}: market back {price:.2f} is at or above our minimum {out['min_price']:.2f}"]
    else:
        verdict = "OFFER"     # rest at our price and see if it is matched by the cut-off
        reasons = [(f"{lab}: market back {price:.2f} is below our minimum {out['min_price']:.2f}: offer at "
                    f"{out['min_price']:.2f} or better and wait for a layer") if price is not None
                   else f"{lab}: no market price yet: offer at {out['min_price']:.2f} or better"]
    out["verdict"] = verdict
    out["reasons"] = reasons
    if price is not None:
        ps = q if side == "UNDER" else p
        out["edge_pp"] = (ps - 1 / price) * 100
        out["ev_pct"] = (ps * (price - 1) * (1 - COMMISSION) - (1 - ps)) * 100
    return out

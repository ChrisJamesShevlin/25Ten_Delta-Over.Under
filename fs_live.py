"""Flashscore live data for the HT app (same Playwright approach as the snooker scraper).

list_matches()          -> today's matches in the four English leagues, with status and score
first_half_stats(mid)   -> first-half stats for one match (xG, shots, big chances, ...)

Reads public pages in a headless browser, a few requests per half-time. Page
layout can change without notice; if parsing breaks, the app still works with
manual entry.
"""
import re

from playwright.sync_api import sync_playwright

LEAGUES = {"E0": "premier-league", "E1": "championship", "E2": "league-one", "E3": "league-two"}

# Flashscore label -> (app field, how to combine home/away)
STAT_MAP = {                      # Flashscore label -> field stem; each gives <stem>_home and <stem>_away
    "Expected goals (xG)": "xg",
    "xG on target (xGOT)": "xgot",
    "Total shots": "shots",
    "Shots on target": "sot",
    "Big chances": "big_chances",
    "Touches in opposition box": "box_touches",
    "Corner kicks": "corners",
    "Fouls": "fouls",
    "Errors leading to shot": "errors_to_shot",
    "Ball possession": "possession",
    "Yellow cards": "yellow_cards",
    "Red cards": "red_cards",
}


def _num(s):
    m = re.search(r"-?\d+(\.\d+)?", s or "")
    return float(m.group()) if m else None


def _browser(p):
    b = p.chromium.launch()
    return b, b.new_page()


def list_matches():
    """[{mid, league, home, away, status, score}] for the four leagues, today."""
    out = []
    with sync_playwright() as p:
        b, pg = _browser(p)
        try:
            for lg, slug in LEAGUES.items():
                pg.goto(f"https://www.flashscore.com/football/england/{slug}/",
                        wait_until="domcontentloaded", timeout=30000)
                pg.wait_for_timeout(3000)
                for row in pg.locator("div.event__match").all():
                    rid = (row.get_attribute("id") or "")[4:]
                    parts = [x.strip() for x in row.inner_text().split("\n") if x.strip()]
                    if not rid or len(parts) < 3:
                        continue
                    nums = [x for x in parts[1:] if re.fullmatch(r"\d+", x)]   # parts[0] is the clock
                    names = [x for x in parts[1:] if not re.fullmatch(r"\d+", x) and x not in ("PREVIEW",)]
                    if len(names) < 2:
                        continue
                    out.append({"mid": rid, "league": lg, "status": parts[0],
                                "home": names[0], "away": names[1],
                                "score": "-".join(nums[:2]) if len(nums) >= 2 else ""})
        finally:
            b.close()
    return _today_only(out)


def _today_only(matches, today=None):
    """Keep today's matches only. Flashscore league pages also list the next days' fixtures (and older results)
    with a 'DD.MM. HH:MM' status; today's show a bare 'HH:MM' or a live/half-time/finished status.
    Order: live and half-time first, then by kick-off time, finished last."""
    from datetime import date
    today = today or date.today()
    keep = []
    for m in matches:
        d = re.match(r"(\d{1,2})\.(\d{1,2})\.", m["status"])
        if d and (int(d.group(1)), int(d.group(2))) != (today.day, today.month):
            continue
        keep.append(m)

    def key(m):
        st = m["status"]
        t = re.search(r"(\d{1,2}):(\d{2})$", st)
        if t and not m.get("score"):
            return (1, int(t.group(1)) * 60 + int(t.group(2)))   # not started: by kick-off
        if re.search(r"finish|after|ft|awarded|postponed|cancel", st, re.I):
            return (2, 0)
        return (0, 0)                                              # live / half-time
    return sorted(keep, key=key)


def first_half_stats(mid):
    """{field: value} from the 1st-half stats tab. Empty dict if unavailable."""
    with sync_playwright() as p:
        b, pg = _browser(p)
        try:
            pg.goto(f"https://www.flashscore.com/match/football/{mid}/",
                    wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(2500)
            hrefs = pg.eval_on_selector_all("a[href]", "els=>els.map(e=>e.getAttribute('href'))")
            stats = [h for h in hrefs if h and "/summary/stats/" in h]
            if not stats:
                return {}
            url = "https://www.flashscore.com" + re.sub(r"/summary/stats/[^?]*", "/summary/stats/1st-half/", stats[0])
            pg.goto(url, wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(3000)
            lines = [x.strip() for x in pg.locator("body").inner_text().split("\n") if x.strip()]
        finally:
            b.close()

    return _parse_stats(lines)


INCIDENTS_JS = """()=>[...document.querySelectorAll('.smv__timeBox')].map(t=>{
  const row=t.closest('[class*=smv__participantRow]')||t.parentElement;
  return {side: row.className.includes('homeParticipant') ? 'home' : (row.className.includes('awayParticipant') ? 'away' : ''),
          min: t.textContent.trim(), icons: [...row.querySelectorAll('svg[data-icon]')].map(s=>s.getAttribute('data-icon'))}})"""


def first_half_cards(incidents):
    """Summary-page incidents -> first-half yellow/red cards per side (the 1st-half stats tab has no card rows).
    A second yellow counts as a red; its earlier yellow is already counted as a yellow."""
    out = {"yellow_cards_home": 0.0, "yellow_cards_away": 0.0, "red_cards_home": 0.0, "red_cards_away": 0.0}
    for inc in incidents or []:
        m = re.match(r"(\d+)", inc.get("min", ""))
        if not m or int(m.group(1)) > 45 or inc.get("side") not in ("home", "away"):
            continue
        for icon in inc.get("icons", []):
            if icon == "incidents_yellow-card":
                out["yellow_cards_" + inc["side"]] += 1
            elif icon.startswith("incidents_red-card"):
                out["red_cards_" + inc["side"]] += 1
    return out


def _parse_stats(lines):
    """Stats-tab text lines (home value, label, away value) -> {<stem>_home, <stem>_away}. One parser for both callers."""
    out = {}
    for i, line in enumerate(lines[1:-1], start=1):
        if line in STAT_MAP and STAT_MAP[line] + "_home" not in out:
            stem = STAT_MAP[line]
            h, a = _num(lines[i - 1]), _num(lines[i + 1])
            if h is None or a is None:
                continue
            out[stem + "_home"], out[stem + "_away"] = h, a
    return out


def pre_match_o25(mid):
    """Bookmaker consensus pre-match Over 2.5 from Flashscore's odds tab (stays up after kick-off).

    Each bookmaker's Over/Under 2.5 pair is de-margined (1/over over 1/over+1/under); returns
    (fair price = 1/median probability, number of bookmakers) or (None, 0)."""
    with sync_playwright() as p:
        b, pg = _browser(p)
        try:
            pg.goto(f"https://www.flashscore.com/match/football/{mid}/", wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(2500)
            hrefs = pg.eval_on_selector_all("a[href]", "els=>els.map(e=>e.getAttribute('href'))")
            odds = [h for h in hrefs if h and "/odds/" in h]
            if not odds:
                return None, 0
            url = "https://www.flashscore.com" + re.sub(r"/odds/[^?]*", "/odds/over-under/full-time/", odds[0])
            pg.goto(url, wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(4000)
            t = [x.strip() for x in pg.locator("body").inner_text().split("\n") if x.strip()]
        finally:
            b.close()
    probs = []
    for i in range(len(t) - 2):
        if t[i] == "2.5":
            o, u = _num(t[i + 1]), _num(t[i + 2])
            if o and u and o > 1 and u > 1 and re.fullmatch(r"\d+\.\d+", t[i + 1]) and re.fullmatch(r"\d+\.\d+", t[i + 2]):
                probs.append((1 / o) / (1 / o + 1 / u))
    if not probs:
        return None, 0
    probs.sort()
    med = probs[len(probs) // 2]
    return round(1 / med, 2), len(probs)


def match_state(mid):
    """Status, score, minute and first-half stats for one match, in one browser session.

    minute_2h = minutes into the second half (None before it starts)."""
    with sync_playwright() as p:
        b, pg = _browser(p)
        try:
            pg.goto(f"https://www.flashscore.com/match/football/{mid}/",
                    wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(2500)

            def txt(sel):
                loc = pg.locator(sel)
                return loc.first.inner_text().strip() if loc.count() else ""

            status = " ".join(txt(".detailScore__status").split())
            score = "".join(txt(".detailScore__wrapper").split())
            home = txt(".duelParticipant__home")
            away = txt(".duelParticipant__away")
            venue, venue_town = "", ""
            body = [x.strip() for x in pg.locator("body").inner_text().split("\n") if x.strip()]
            if "VENUE:" in body:
                i = body.index("VENUE:")
                venue = body[i + 1] if i + 1 < len(body) else ""
                nxt = body[i + 2] if i + 2 < len(body) else ""
                m_town = re.fullmatch(r"\((.+)\)", nxt)
                venue_town = m_town.group(1) if m_town else venue
            cards = first_half_cards(pg.evaluate(INCIDENTS_JS))   # summary page = the incidents list
            hrefs = pg.eval_on_selector_all("a[href]", "els=>els.map(e=>e.getAttribute('href'))")
            stats_links = [h for h in hrefs if h and "/summary/stats/" in h]
            stats = {}
            if stats_links:
                url = "https://www.flashscore.com" + re.sub(r"/summary/stats/[^?]*", "/summary/stats/1st-half/", stats_links[0])
                pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                pg.wait_for_timeout(3000)
                lines = [x.strip() for x in pg.locator("body").inner_text().split("\n") if x.strip()]
                stats = _parse_stats(lines)
            if stats:
                stats.update(cards)
        finally:
            b.close()

    up = status.upper()
    minute_2h = None
    m = re.search(r"(\d+)(?:\+(\d+))?", status)
    if "2ND HALF" in up and m:
        minute_2h = max(int(m.group(1)) - 45, 0)
    phase = ("half_time" if "HALF TIME" in up or up == "HT" else
             "second_half" if "2ND HALF" in up else
             "first_half" if "1ST HALF" in up else
             "finished" if "FINISHED" in up or "AFTER" in up else
             "not_started" if not score or score == "-" else "other")
    return {"mid": mid, "status": status, "phase": phase, "score": score, "home": home.split("\n")[0],
            "away": away.split("\n")[0], "minute_2h": minute_2h, "stats": stats,
            "venue": venue, "venue_town": venue_town}


if __name__ == "__main__":
    ms = list_matches()
    for m in ms:
        print(m)
    live = [m for m in ms if m["score"]]
    if live:
        print(live[0], first_half_stats(live[0]["mid"]))

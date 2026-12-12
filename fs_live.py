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
STAT_MAP = {
    "Expected goals (xG)": ("xg_total", "sum"),
    "xG on target (xGOT)": ("xgot_total", "sum"),
    "Total shots": ("shots_total", "sum"),
    "Shots on target": ("sot_total", "sum"),
    "Big chances": ("big_chances_total", "sum"),
    "Touches in opposition box": ("box_touches_total", "sum"),
    "Corner kicks": ("corners_total", "sum"),
    "Fouls": ("fouls_total", "sum"),
    "Errors leading to shot": ("errors_to_shot_total", "sum"),
    "Ball possession": ("possession_home", "home"),
    "Yellow cards": ("bookings_total", "sum"),
    "Red cards": ("red_cards_total", "sum"),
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
    return out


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

    out = {}
    for i, line in enumerate(lines[1:-1], start=1):
        if line in STAT_MAP and STAT_MAP[line][0] not in out:
            field, how = STAT_MAP[line]
            h, a = _num(lines[i - 1]), _num(lines[i + 1])
            if h is None or a is None:
                continue
            out[field] = round(h + a, 2) if how == "sum" else h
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
            hrefs = pg.eval_on_selector_all("a[href]", "els=>els.map(e=>e.getAttribute('href'))")
            stats_links = [h for h in hrefs if h and "/summary/stats/" in h]
            stats = {}
            if stats_links:
                url = "https://www.flashscore.com" + re.sub(r"/summary/stats/[^?]*", "/summary/stats/1st-half/", stats_links[0])
                pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                pg.wait_for_timeout(3000)
                lines = [x.strip() for x in pg.locator("body").inner_text().split("\n") if x.strip()]
                for i, line in enumerate(lines[1:-1], start=1):
                    if line in STAT_MAP and STAT_MAP[line][0] not in stats:
                        field, how = STAT_MAP[line]
                        h, a = _num(lines[i - 1]), _num(lines[i + 1])
                        if h is not None and a is not None:
                            stats[field] = round(h + a, 2) if how == "sum" else h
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

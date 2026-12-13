# 25Ten Delta · Half-time

A personal tool for one specific football bet: **at half-time, will there be 2 or more goals in the second half?**

It starts from the Betfair price, adds what you see while watching the first half, and gives one of three answers:
**value OVER**, **value UNDER**, or **no bet**. It is an experiment in whether live match reading can beat a liquid
market. It is not a tipping service, and nothing here is proven yet.

![Your reads, entered at half-time](docs/reads.png)

## How it works

1. **Pick a match.** Today's English league fixtures (Premier League to League Two) are loaded from Flashscore.
   Once you watch a match, the score, first-half stats and Betfair prices fill in automatically.
2. **Enter your reads at the break.** These cover what the stats feed can't see: tempo, how the half trended, each
   team's likely second-half approach, team shapes, counter-attack danger, body language, game temperature, team mood,
   and a 1 to 5 rating of each side's attack, midfield and defence.
3. **The app starts from the market.** The Betfair price for Over (half-time goals + 1.5) is taken as the baseline.
   Your reads and the first-half stats can only move it by a limited amount, about ±6 percentage points.
4. **Nothing bets on its own.** A bet needs signals from at least two *different* themes (pace and openness, chances,
   mood, trend, game state) and a gap of at least 2 points against the market. Stats move the number but never count
   as a signal, because the market already sees them.
5. **Only bet against the market's lean** (see below).

### Value UNDER

The market expects goals (Over at 1.85), but the reads say the game has gone quiet:

![Under bet](docs/under_bet.png)

### Blocked: agreeing with the market

The same price with reads that say goals. The read agrees with the market, so there is no bet:

![Blocked by the market lean rule](docs/blocked_by_lean.png)

### Value OVER

The market expects a quiet half (Over at 2.60), but the reads see goals coming:

![Over bet](docs/over_bet.png)

*The screenshots use made-up inputs to show each outcome. They are not real bets.*

## The market lean rule

The rule is based on a backtest of 3,065 English league matches (August 2024 to January 2026, two seasons). It uses Betfair half-time
prices at the half-time scores the app covers: 0-0, 1-0, 2-0, 1-1, 2-1 and 3-0.

| Over price at half-time | What the market is saying | What the app allows |
|---|---|---|
| below 2.00 | goals likely | Under only |
| 2.00 to 2.40 | no clear lean | no bet |
| 2.40 or more | a quiet half | Over only |

What the backtest found:

- Overall, the half-time market is close to right. Backing the Over blindly lost about 4.5% after commission.
- When the Over was priced 1.70 to 2.00 (n=525), 47.8% of matches went on to have 2+ more goals, against 52.9%
  implied. Backing the Under there returned about +10% (standard error ±4.7) and was positive in both of those
  seasons. Below 1.70 there were too few matches (n=71) to say.
- Some caution: the 2.00 cut-off was chosen after looking at the data, the prices are last-traded rather than
  guaranteed fills, and a 2% commission was assumed. The real edge, if there is one, is likely smaller.

So the rule doesn't create an edge by itself. It restricts the app to bets where your read disagrees with the crowd.
Whether your reads are good enough is what the log is for.

## Placing bets

When the verdict is TAKE or OFFER, the **Offer bet** button posts a back order on Betfair. The order starts one tick
inside the best lay price and steps towards the best back price, but never below the minimum the model accepts. It is
cancelled automatically if a goal goes in, if more than 4 minutes of the second half have passed, or if the verdict
changes. Bets are only placed at half-time.

Every read is logged, bets and no-bets alike. Results are settled automatically from Flashscore. The logs live in a
separate private repository.

## Running it

```bash
pip install flask requests pandas numpy playwright
playwright install chromium
./start_app.sh            # starts on http://127.0.0.1:8060 and opens the browser
./install_launcher.sh     # optional: adds a "25Ten Delta" icon to the Linux applications menu
```

| File | What it does |
|---|---|
| `app.py` | Flask app: page, live watcher, logging |
| `model.py` | Poisson second-half model, market anchor, signal and lean rules |
| `config.json` | every weight, read option and threshold, with notes on where each came from |
| `fs_live.py` | Flashscore fixtures, live score and first-half stats (headless Chromium) |
| `bf_live.py` | Betfair Over/Under prices |
| `orders.py` | works a live back order and logs it |
| `weather.py` | stadium weather from Open-Meteo (free, no key) |
| `fit_stats.py` | fits the first-half stat weights from historical data |

Notes:

- **Betfair:** prices and orders use a separate Betfair API client (`betfair_api.py`, with login and
  `listMarketBook`/`placeOrders`), which is not included here. Point `BETFAIR_API_PATH` at your own. Without it, you
  can type prices in by hand.
- **Flashscore:** the data is scraped from the public site for personal use. Check their terms before using it for
  anything else.
- **Logs:** written to `logs/`, which is gitignored. Make it its own git repo if you want the 30-minute backups.

## Disclaimer

This is a personal research project, not betting advice. Betting markets are hard to beat, and most people who try
lose money. Only bet what you can afford to lose. 18+. Help: [BeGambleAware](https://www.begambleaware.org).

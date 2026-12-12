"""Fit first-half stat weights for the HT 0-0 model.

Weights sit ON TOP of the measured pre-match Over 2.5 fit already in config.json (used as a fixed offset),
so each weight answers: given the pre-match price, how much does this first-half stat move the chance of
2+ second-half goals? Ridge-shrunk toward 0, strength picked by 5-fold cross-validation, so noisy stats get
small weights instead of made-up ones.

Usage: python3 fit_stats.py <stats.pkl>      prints the measured weights (compare with the judgement weights in use)
       --write REPLACES the judgement weights in config.json with the measured ones: only on the user's say-so
Rerun when more data (historical or your own reads_log.csv) is available."""
import json, math, sys
from pathlib import Path
import numpy as np
import pandas as pd

CFG = Path(__file__).parent / "config.json"
# app stat name -> how it is built from the home/away values (same names as the live app)
FEATURES = {
    "xg": "First-half xG (both)", "shots": "Total shots (both)", "sot": "Shots on target (both)",
    "corners": "Corners (both)", "box": "Touches in opp. box (both)", "bigch": "Big chances (both)",
    "fouls": "Fouls (both)", "poss_gap": "Possession gap (pts)", "xg_gap": "xG gap between teams",
    "xgot": "xG on target (both)",
}
# captured live but no historical data yet: BEST GUESSES (label, mean, sd, log-odds per unit) until your log refits them
UNFITTED = {"yc": ("Yellow cards (both)", 1.5, 1.2, 0.02), "err": ("Errors leading to shot (both)", 0.3, 0.6, 0.06)}


def offset(cfg, lg, q):
    fit = cfg["pre_match_o25"]
    q = np.clip(q, 0.15, 0.90)
    return np.array([fit["intercepts"][l] for l in lg]) + fit["slope"] * np.log(q / (1 - q))


def ridge_logit(X, y, off, lam, iters=50):
    b = np.zeros(X.shape[1])
    for _ in range(iters):
        p = 1 / (1 + np.exp(-(off + X @ b)))
        W = p * (1 - p)
        H = X.T @ (X * W[:, None]) + lam * np.eye(X.shape[1])
        b += np.linalg.solve(H, X.T @ (y - p) - lam * b)
    return b


def main(path, write=False):
    cfg = json.loads(CFG.read_text())
    d = pd.read_pickle(path)
    d["poss_gap"] = (d.poss_h - d.poss_a).abs()
    d["xg_gap"] = (d.xg_h - d.xg_a).abs()
    cols = list(FEATURES)
    mean = d[cols].mean(); sd = d[cols].std()
    Z = ((d[cols] - mean) / sd).fillna(0.0).values      # missing stat = average = no effect
    off = offset(cfg, d.lg.values, d.q.values)
    y = d.y.values
    rng = np.random.default_rng(0); folds = rng.integers(0, 5, len(d))
    def cv(lam):
        ll = 0
        for k in range(5):
            tr, te = folds != k, folds == k
            b = ridge_logit(Z[tr], y[tr], off[tr], lam)
            p = np.clip(1 / (1 + np.exp(-(off[te] + Z[te] @ b))), 1e-6, 1 - 1e-6)
            ll += -np.sum(y[te] * np.log(p) + (1 - y[te]) * np.log(1 - p))
        return ll / len(d)
    grid = [1, 3, 10, 30, 100, 300, 1000]
    scores = {lam: cv(lam) for lam in grid}
    lam = min(scores, key=scores.get)
    b = ridge_logit(Z, y, off, lam)
    print(f"n={len(d)}  cross-validated log loss by shrinkage: " + ", ".join(f"{k}: {v:.4f}" for k, v in scores.items()))
    print(f"chosen shrinkage {lam}")
    w = {c: {"label": FEATURES[c], "weight_per_sd": round(float(bi), 4), "mean": round(float(mean[c]), 3), "sd": round(float(sd[c]), 3)}
         for c, bi in zip(cols, b)}
    for c, v in w.items():
        print(f"  {v['label']:28} weight {v['weight_per_sd']:+.4f} per SD (SD {v['sd']}, mean {v['mean']})")
    for c, (lab, mu, sdv, per_unit) in UNFITTED.items():
        w[c] = {"label": lab, "weight_per_sd": round(per_unit * sdv, 4), "mean": mu, "sd": sdv,
                "note": f"GUESS, not fitted: {per_unit:+.2f} log-odds per unit; refit from your log"}
    if write:
        cfg["first_half_stats"] = {
            "_note": f"MEASURED, ridge-shrunk (lambda {lam}, 5-fold CV) on {len(d)} HT 0-0 games, E0-E3 2024/25-2025/26, "
                     "on top of the pre-match Over 2.5 fit. Logit change = sum(weight * (value - mean) / sd). "
                     "Missing stat = no effect. Refit with fit_stats.py as data grows; edit weights by hand to tweak.",
            "weights": w}
        CFG.write_text(json.dumps(cfg, indent=1, ensure_ascii=False))
        print("written to config.json")


if __name__ == "__main__":
    main(sys.argv[1], "--write" in sys.argv)

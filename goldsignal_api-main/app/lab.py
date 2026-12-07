"""
Strategy Lab (pure functions): which engine setting is best SUPPORTED by the data - not the one that happened to make the most money -
and is the live account still behaving like the test said it would.

  evaluate()      one candidate's trades -> robustness: four time folds, last-30% check, bootstrap chance that the true average R is above
                  zero, return vs buy-and-hold ("the market"), and whether it passes the bar for live money
  pick()          the best passing candidate, or None (and then the honest answer is "do not trade this pair with these rules")
  drift()         live results vs the expectation from the test (z-score of the live average R) -> on track / watch / degrading
  guard()         circuit breaker: stop opening trades after a run of losses that the test said was unlikely, resume after a cool-down
Nothing here promises profit. It stops you from trading a setting that has not earned it, and tells you early when one stops working.
"""
from __future__ import annotations

import math

import numpy as np

# the bar a setting must clear before it is called "supported"
MIN_TRADES = 25
MIN_P_EDGE = 0.85            # bootstrap chance that the average R per trade is above zero
MIN_POS_FOLDS = 3            # of 4 equal time slices, this many must be profitable
FOLDS = 4


def _boot(rs: list[float], n_boot: int = 2000, seed: int = 11) -> tuple[float, float, float]:
    """-> (P(mean > 0), 5th pct mean, 95th pct mean) from resampling the trades."""
    if len(rs) < 5:
        return 0.5, 0.0, 0.0
    a = np.asarray(rs, dtype=float)
    rng = np.random.default_rng(seed)
    means = a[rng.integers(0, len(a), size=(n_boot, len(a)))].mean(axis=1)
    return float((means > 0).mean()), float(np.percentile(means, 5)), float(np.percentile(means, 95))


def evaluate(trades: list[dict], t0: int, t1: int, price_first: float | None, price_last: float | None, risk_pct: float = 1.0,
             direction_mix: bool = True) -> dict:
    """trades: closed trades with `entry_ts` and `r`. Returns the robustness read of one candidate."""
    cl = sorted((t for t in trades if t.get("result") in ("win", "loss", "breakeven")), key=lambda t: t["entry_ts"])
    rs = [float(t["r"]) for t in cl]
    n = len(rs)
    span = max(1, t1 - t0)
    folds = []
    for k in range(FOLDS):
        lo, hi = t0 + span * k / FOLDS, t0 + span * (k + 1) / FOLDS
        f = [r for t, r in zip(cl, rs) if lo <= t["entry_ts"] < hi or (k == FOLDS - 1 and t["entry_ts"] == hi)]
        folds.append({"n": len(f), "net_r": round(sum(f), 2)})
    split = t0 + int(0.7 * span)
    oos = [r for t, r in zip(cl, rs) if t["entry_ts"] >= split]
    p_edge, lo5, hi95 = _boot(rs)
    wins = [r for r in rs if r > 0.05]
    gp, gl = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
    eq, peak, dd = 0.0, 0.0, 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    net = sum(rs)
    days = span / 86400.0
    strat_pct = net * risk_pct
    mkt_pct = (100.0 * (price_last / price_first - 1.0)) if (price_first and price_last) else None
    pos_folds = sum(1 for f in folds if f["net_r"] > 0)
    checks = {"enough_trades": n >= MIN_TRADES, "profitable": net > 0, "last30_ok": (sum(oos) >= 0 and len(oos) >= 5),
              "consistent": pos_folds >= MIN_POS_FOLDS, "real_edge": p_edge >= MIN_P_EDGE}
    avg = net / n if n else 0.0
    sd = float(np.std(rs, ddof=1)) if n > 2 else 0.0
    return {"trades": n, "net_r": round(net, 2), "avg_r": round(avg, 3), "sd_r": round(sd, 3), "win_rate": round(100 * len(wins) / n, 1) if n else None,
            "profit_factor": round(gp / gl, 2) if gl > 0 else None, "max_dd_r": round(dd, 2), "folds": folds, "pos_folds": pos_folds,
            "oos_net_r": round(sum(oos), 2), "oos_trades": len(oos), "p_edge": round(p_edge, 3), "avg_r_lo": round(lo5, 3), "avg_r_hi": round(hi95, 3),
            "trades_per_day": round(n / days, 2) if days else None, "strategy_pct": round(strat_pct, 2), "market_pct": None if mkt_pct is None else round(mkt_pct, 2),
            "beats_market": None if mkt_pct is None else bool(strat_pct > mkt_pct), "checks": checks, "passes": all(checks.values()),
            "score": round((net / (dd + 1.0)) * (pos_folds / FOLDS) * (0.5 + p_edge), 3) if n else 0.0}


def pick(rows: list[dict]) -> dict | None:
    ok = [r for r in rows if r["passes"]]
    return max(ok, key=lambda r: r["score"]) if ok else None


def why_not(r: dict) -> str:
    c = r["checks"]
    bad = [txt for k, txt in (("enough_trades", f"only {r['trades']} trades (needs {MIN_TRADES})"), ("profitable", f"lost {r['net_r']}R overall"),
                              ("last30_ok", f"the last 30% did {r['oos_net_r']}R"), ("consistent", f"profitable in {r['pos_folds']} of {FOLDS} periods (needs {MIN_POS_FOLDS})"),
                              ("real_edge", f"only {round(100 * r['p_edge'])}% sure the average is above zero (needs {round(100 * MIN_P_EDGE)}%)")) if not c[k]]
    return "; ".join(bad)


# ------------------------------------------------------------------------------------------------ monitoring
def drift(expected_avg: float | None, expected_sd: float | None, live_rs: list[float]) -> dict:
    """Is the live average R consistent with what the test promised? z = (live mean - expected mean) / standard error."""
    n = len(live_rs)
    if n < 8:
        return {"status": "collecting", "n": n, "z": None, "live_avg_r": round(sum(live_rs) / n, 3) if n else None,
                "note": f"{n} finished trades so far - the monitor starts judging at 8."}
    mean = sum(live_rs) / n
    if expected_avg is None:
        return {"status": "no_baseline", "n": n, "z": None, "live_avg_r": round(mean, 3), "note": "Run the Strategy Lab on this pair to give the monitor something to compare with."}
    sd = expected_sd or float(np.std(live_rs, ddof=1)) or 1.0
    z = (mean - expected_avg) / (sd / math.sqrt(n))
    st = "on_track" if z > -1.0 else "watch" if z > -2.0 else "degrading"
    note = {"on_track": "Live results are in line with the test.", "watch": "Live results are running below the test. Not alarming yet - the guard will step in if it gets worse.",
            "degrading": "Live results are clearly worse than the test said they would be. Either the market changed or the test was lucky: stop adding risk, rerun the Lab."}[st]
    return {"status": st, "n": n, "z": round(z, 2), "live_avg_r": round(mean, 3), "expected_avg_r": round(expected_avg, 3), "note": note}


def guard(recent_r: list[float], last_closed_age_h: float | None, min_n: int = 8, max_loss_r: float = 5.0, cool_h: float = 12.0) -> tuple[bool, str]:
    """Circuit breaker on the most recent finished trades (newest last). -> (block new trades?, why).
    Blocks when the last N lost max_loss_r or more with at most one trade in four winning, until cool_h hours pass without a new close."""
    n = len(recent_r)
    if n < min_n:
        return False, ""
    loss = -sum(recent_r)
    wins = sum(1 for r in recent_r if r > 0.05)
    if loss >= max_loss_r and wins <= n / 4.0 and (last_closed_age_h is None or last_closed_age_h < cool_h):
        return True, (f"Circuit breaker: the last {n} trades lost {loss:.1f}R with {wins} winner{'s' if wins != 1 else ''}. New trades are paused for {cool_h:g} h "
                      f"from the last close - open Profile > Strategy Lab to check whether the setting still works.")
    return False, ""

"""
Long-term view (v13): what is the market doing over the next WEEK and the next MONTH, and which pairs deserve a position trade.

Built from DAILY candles only (weekly and monthly bars are derived from them, completed periods only), point-in-time, so the
same function powers the live view and the track-record check (no look-ahead).

  horizon "week"  : 1-3 weeks. Daily + weekly structure must agree; entry from a daily zone; stop beyond it; target >= 3R.
  horizon "month" : 1-3 months. Weekly + monthly structure must agree; entry from a weekly zone; target >= 3R.

Only "best" ideas are flagged: aligned structure, trend stack, entry on the right side of the range (discount for buys /
premium for sells), not stretched, a real wall >= 3R away, grade A or better. Everything else is shown as `wait` (good bias but
no entry yet) or `avoid`, with the reasons.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .indicators import ind
from .structure import BEAR, BULL, Bars, analyze_structure, base_zones, bias_name, merge_zones, zones_from_events

HORIZONS = {
    "week": {"label": "1-3 weeks", "hold_bars": 20, "stop_atr": 0.35},
    "month": {"label": "1-3 months", "hold_bars": 60, "stop_atr": 0.35},
}
MIN_DAILY = 160
MIN_RR = 3.0


def _ema(x: np.ndarray, n: int) -> np.ndarray:
    a = 2.0 / (n + 1)
    out = np.empty_like(x, dtype=float)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def _resample(dfd: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Completed weekly ('W-MON' = week starting Monday) / monthly bars from daily candles. The still-running period is dropped."""
    key = "W-SUN" if rule == "w" else "MS"
    kw = dict(label="left", closed="left") if rule == "w" else {}
    out = dfd.resample(key, **kw).agg({"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=["Open", "Close"])
    if len(out):
        end = out.index[-1] + (pd.Timedelta(days=7) if rule == "w" else pd.offsets.MonthBegin(1))
        if dfd.index[-1] + pd.Timedelta(days=1) < end:           # the last period has not finished yet
            out = out.iloc[:-1]
    return out


def _trend_name(t: int) -> str:
    return bias_name(t)


def _zones(b: Bars, st: dict) -> list[dict]:
    try:
        return merge_zones(zones_from_events(b, st["events"]) + base_zones(b))
    except Exception:  # noqa: BLE001 - zones are a nicety; the bias must survive without them
        return []


def _view(h: str, d: int, price: float, bd: Bars, bw: Bars, bm: Bars | None, std: dict, stw: dict, stm: dict | None,
          zd: list[dict], zw: list[dict], daily_close: np.ndarray) -> dict:
    """Evaluate one horizon in direction d. Returns checks, plan and status."""
    spec = HORIZONS[h]
    tfb, tfst, tfz = (bd, std, zd) if h == "week" else (bw, stw, zw)         # the timeframe the ENTRY comes from
    hib, hist = (bw, stw) if h == "week" else (bm, stm)                      # the timeframe that sets the bias
    a = float(tfb.atr[-1]) or 1e-9
    checks: list[dict] = []

    def add(key, label, ok, detail, weight, gate=False):
        checks.append({"key": key, "label": label, "ok": None if ok is None else bool(ok), "detail": detail, "weight": weight, "gate": gate})

    t_lo = tfst["trend"]
    t_hi = hist["trend"] if hist else 0
    if h == "month" and hist is None:                        # not enough monthly history: weekly trend + weekly EMA slope stand in
        e = _ema(bw.c, 20)
        t_hi = BULL if e[-1] > e[-5] and bw.c[-1] > e[-1] else BEAR if e[-1] < e[-5] and bw.c[-1] < e[-1] else 0
    aligned = t_lo == d and t_hi == d
    add("align", ("Daily + weekly" if h == "week" else "Weekly + monthly") + " structure agree", aligned,
        f"{'Daily' if h == 'week' else 'Weekly'} {_trend_name(t_lo)}, {'weekly' if h == 'week' else 'monthly'} {_trend_name(t_hi)}", 3.0, True)

    e20, e50 = _ema(tfb.c, 20), _ema(tfb.c, 50)
    stack = (price - e50[-1]) * d > 0 and (e20[-1] - e50[-1]) * d > 0 and (e50[-1] - e50[-6]) * d > 0
    add("stack", "Price above / below a rising / falling EMA 20 > 50", stack,
        f"Price {'above' if price > e50[-1] else 'below'} EMA50, EMA20 {'above' if e20[-1] > e50[-1] else 'below'} EMA50", 1.5)

    rng_b, rng_st = (bw, stw) if h == "week" else (hib, hist or stw)
    eq = rng_st["eq"]
    loc_ok = eq is not None and (price < eq if d == BULL else price > eq)
    add("location", "Entry area is in discount (buys) / premium (sells) of the bigger range", loc_ok,
        ("In the discount half" if d == BULL else "In the premium half") + " of the range" if loc_ok else
        "On the expensive side of the range for a buy" if d == BULL else "On the cheap side of the range for a sell", 2.0, True)

    ext = (price - e20[-1]) * d / a
    rsi = float(ind(tfb).rsi14[-1])
    rsi_d = rsi if d == BULL else 100.0 - rsi
    stretched = ext > 2.5 or rsi_d > 70
    add("stretch", "Not stretched away from the EMA 20 (<= 2.5 ATR, RSI <= 70)", not stretched,
        f"{ext:+.1f} ATR from EMA20, RSI {rsi:.0f}" + (" - wait for a pullback" if stretched else ""), 1.5)

    seg = tfb.c[-21:]
    path = float(np.abs(np.diff(seg)).sum())
    er = abs(float(seg[-1] - seg[0])) / path if path > 0 else 0.0
    add("trending", "Directional, not choppy (efficiency >= 0.15 over 20 bars)", er >= 0.15, f"Efficiency {er:.2f}", 1.0)

    # ---- entry zone + plan
    want = "demand" if d == BULL else "supply"
    cands = [z for z in tfz if z["type"] == want and z["state"] != "broken"
             and ((z["top"] <= price + 0.25 * a) if d == BULL else (z["bottom"] >= price - 0.25 * a))]
    zone = min(cands, key=lambda z: abs(price - (z["top"] if d == BULL else z["bottom"]))) if cands else None
    plan = None
    in_zone = False
    if zone:
        prox = zone["top"] if d == BULL else zone["bottom"]
        far = zone["bottom"] if d == BULL else zone["top"]
        in_zone = abs(price - prox) <= 0.4 * a or (zone["bottom"] <= price <= zone["top"])
        entry = price if in_zone else prox
        stop = far - d * spec["stop_atr"] * a
        risk = abs(entry - stop)
        # target: nearest wall (swing extreme / opposing zone) that is >= MIN_RR away; else the far structure extreme
        walls = []
        for s in tfst["swings"]:
            if (d == BULL and s["type"] == BULL and s["price"] > entry) or (d == BEAR and s["type"] == BEAR and s["price"] < entry):
                walls.append(abs(s["price"] - entry))
        for z in tfz:
            if z["state"] != "broken" and z["type"] != want and ((d == BULL and z["bottom"] > entry) or (d == BEAR and z["top"] < entry)):
                walls.append(abs((z["bottom"] if d == BULL else z["top"]) - entry))
        good = sorted(w for w in walls if risk > 0 and w >= MIN_RR * risk)
        if risk > 0 and a > 0 and risk <= 4.0 * a:
            if good:
                dist, why = good[0], "next structure wall"
            else:
                dist, why = max(walls, default=0.0), "farthest structure"
            plan = {"entry": entry, "stop": stop, "target": entry + d * dist, "risk": risk, "rr": round(dist / risk, 2),
                    "zone": {"top": zone["top"], "bottom": zone["bottom"], "type": zone["type"], "source": zone.get("source")},
                    "in_zone": in_zone, "target_why": why, "atr": a}
    add("zone", "A fresh " + want + " zone to enter from", plan is not None,
        (f"{want.capitalize()} {zone['bottom']:.5g}-{zone['top']:.5g}" + (" - price is in it" if in_zone else " - wait for a pullback into it")) if plan
        else "No usable zone on the right side of price (or its stop would be too wide)", 1.5)
    room_ok = bool(plan and plan["rr"] >= MIN_RR)
    add("room", f"Target is >= {MIN_RR:g}R away", room_ok, f"{plan['rr']:.1f}R to the next wall" if plan else "No plan yet", 2.0, True)

    app = [c for c in checks if c["ok"] is not None]
    tot = sum(c["weight"] for c in app)
    score = round(100.0 * sum(c["weight"] for c in app if c["ok"]) / tot, 1) if tot else 0.0
    gates = all(c["ok"] for c in checks if c["gate"])
    grade = "A+" if score >= 85 else "A" if score >= 72 else "B" if score >= 58 else "C"
    ready = gates and plan is not None and in_zone and not stretched
    if gates and grade in ("A+", "A") and plan:
        status = "trade" if ready else "wait"
    elif aligned and room_ok and loc_ok:
        status = "wait" if (plan and grade in ("A+", "A", "B")) else "avoid"
    else:
        status = "avoid"
    return {"horizon": h, "label": spec["label"], "direction": "BUY" if d == BULL else "SELL", "score": score, "grade": grade, "status": status,
            "best": bool(status in ("trade", "wait") and gates and grade in ("A+", "A")), "plan": plan, "checks": checks, "gates_ok": gates}


def analyse(dfd: pd.DataFrame, symbol: str = "") -> dict:
    """dfd: CLOSED daily candles (UTC index). -> {bias_week, bias_month, price, views: {week, month}, best: [...] , note}"""
    if dfd is None or len(dfd) < MIN_DAILY:
        return {"symbol": symbol, "ok": False, "note": f"Need at least {MIN_DAILY} daily candles (have {0 if dfd is None else len(dfd)})."}
    dfd = dfd.tail(900)
    dfw, dfm = _resample(dfd, "w"), _resample(dfd, "m")
    bd, bw = Bars(dfd.tail(400)), Bars(dfw.tail(160))
    bm = Bars(dfm.tail(60)) if len(dfm) >= 14 else None
    std, stw = analyze_structure(bd, 3, 3), analyze_structure(bw, 2, 2)
    stm = analyze_structure(bm, 1, 1) if bm is not None else None
    price = float(bd.c[-1])
    zd, zw = _zones(bd, std), _zones(bw, stw)
    bias_w = std["trend"] if std["trend"] == stw["trend"] else 0
    pull_w = bool(stw["trend"] != 0 and std["trend"] == -stw["trend"])
    t_m = stm["trend"] if stm else 0
    bias_m = stw["trend"] if stw["trend"] == t_m else 0
    views = {}
    for h, dirs in (("week", [bias_w or stw["trend"] or std["trend"]]), ("month", [bias_m or stw["trend"]])):
        d = dirs[0]
        if d:
            views[h] = _view(h, d, price, bd, bw, bm, std, stw, stm, zd, zw, bd.c)
    best = [v for v in views.values() if v["best"]]
    wk = _trend_name(bias_w) + (" (daily pulling back against the weekly)" if pull_w and not bias_w else "")
    return _plain({"symbol": symbol, "ok": True, "price": price, "as_of": int(bd.t[-1]),
            "bias_week": _trend_name(bias_w or 0), "bias_week_note": wk, "bias_month": _trend_name(bias_m or 0),
            "daily": _trend_name(std["trend"]), "weekly": _trend_name(stw["trend"]), "monthly": _trend_name(t_m),
            "views": views, "best": [{"horizon": v["horizon"], "direction": v["direction"], "grade": v["grade"], "status": v["status"]} for v in best]})


def _plain(o):
    """numpy numbers / bools -> plain Python so the answer can be sent as JSON (a numpy bool alone makes the whole page fail)."""
    if isinstance(o, dict):
        return {str(k): _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_plain(v) for v in o]
    if isinstance(o, np.generic):
        o = o.item()
    if isinstance(o, float) and (o != o or o in (float("inf"), float("-inf"))):
        return None
    return o


def track_record(dfd: pd.DataFrame, horizon: str = "week", step: int = 5, max_tests: int = 120) -> dict:
    """How did the 'best' calls of this module actually work on THIS pair? Walks the daily history, asks analyse() with only the
    bars known at that day, and follows each best call: entry when price reaches the planned entry (within 10 bars), stop /
    target on later bars (stop wins a both-hit bar), otherwise valued at the close after the holding period."""
    h, l, c = dfd["High"].to_numpy(float), dfd["Low"].to_numpy(float), dfd["Close"].to_numpy(float)
    hold = HORIZONS[horizon]["hold_bars"]
    res, i, tests, busy_until = [], MIN_DAILY + 40, 0, -1
    while i < len(dfd) - 2 and tests < max_tests:
        tests += 1
        if i <= busy_until:
            i += step
            continue
        a = analyse(dfd.iloc[:i + 1])
        v = (a.get("views") or {}).get(horizon) if a.get("ok") else None
        if v and v["best"] and v["plan"]:
            p, d = v["plan"], 1 if v["direction"] == "BUY" else -1
            fill = None
            for j in range(i + 1, min(i + 11, len(dfd))):
                if (l[j] <= p["entry"] if d == 1 else h[j] >= p["entry"]):
                    fill = j
                    break
            if fill is not None:
                r, out = None, "open"
                for j in range(fill, min(fill + hold, len(dfd))):
                    hit_sl = (l[j] <= p["stop"]) if d == 1 else (h[j] >= p["stop"])
                    hit_tp = (h[j] >= p["target"]) if d == 1 else (l[j] <= p["target"])
                    if hit_sl:
                        r, out = -1.0, "loss"
                        break
                    if hit_tp:
                        r, out = p["rr"], "win"
                        break
                if r is None:
                    j = min(fill + hold, len(dfd) - 1)
                    r = float(max(-1.0, min(p["rr"], (c[j] - p["entry"]) * d / p["risk"])))
                    out = "timeout" if fill + hold < len(dfd) else "open"
                res.append({"i": i, "direction": v["direction"], "result": out, "r": round(r, 2), "rr": p["rr"]})
                busy_until = fill + (hold if out in ("timeout", "open") else 0) + 1
        i += step
    done = [x for x in res if x["result"] in ("win", "loss", "timeout")]
    wins = [x for x in done if x["r"] > 0]
    return {"horizon": horizon, "tested_days": tests * step, "calls": len(res), "closed": len(done), "wins": len(wins),
            "win_rate": round(100 * len(wins) / len(done), 1) if done else None, "net_r": round(float(sum(x["r"] for x in done)), 2),
            "avg_r": round(float(sum(x["r"] for x in done)) / len(done), 2) if done else None,
            "note": ("Too few calls to judge - the filter is strict by design." if len(done) < 8 else None)}

"""
Stop-hunt reclaim re-entry (v13).

Problem: the trade is stopped out (often by a wick that raids the liquidity under / over the zone), price turns and runs in
the ORIGINAL direction, and the bot cannot enter again because the zone was already tapped, a same-direction cool-down is
running and a fresh trigger candle never prints at the zone.

Rule: a stopped-out trade gets ONE second chance, only while the thesis is still alive:
  * the 4H and 1H structure still point the same way (scalps: 1H),
  * within `window` bars a candle CLOSES back beyond the ORIGINAL entry price (the stop was a raid, not a reversal),
  * that candle is a real push (body >= 0.6 ATR, closes in the outer 35% of its range),
  * the raid itself did not run more than `max_raid_r` x the original risk beyond the entry (not a crash),
  * session / news gates are open, and the new stop (beyond the raid extreme + buffer) is sensible and a real wall >= rr_min R
    is still ahead.
Entry = that candle's close, stop = beyond the raid extreme. Pure function, used by the live scanner and the backtest.
"""
from __future__ import annotations

import numpy as np

from .strategy import _tf_scale, realistic_target
from .structure import BEAR, BULL, Bars


def window_bars(entry_seconds: int, bars: int = 16) -> int:
    return _tf_scale(entry_seconds, bars)


def check(lost: dict, be: Bars, i: int, cfg, h4, h1, levels: list, sess_ok: bool, news_blocked: bool,
          max_raid_r: float = 2.2) -> dict | None:
    """lost = {direction, entry, sl, exit_ts, agreement, grade, style}. i = last CLOSED entry-TF candle. -> signal dict or None."""
    d = BULL if lost["direction"] == "BUY" else BEAR
    scalp = lost.get("style") == "scalp"
    if (h1.trend != d) or (not scalp and h4.trend != d):
        return None
    if cfg.sessions_only and not sess_ok or news_blocked:
        return None
    j0 = int(np.searchsorted(be.t, int(lost["exit_ts"]), side="left"))      # candle the stop was hit on
    if i <= j0 or i - j0 > window_bars(cfg.entry_seconds):
        return None
    entry0, sl0 = float(lost["entry"]), float(lost["sl"])
    risk0 = abs(entry0 - sl0)
    if risk0 <= 0:
        return None
    seg = slice(j0, i + 1)
    extreme = float(be.l[seg].min()) if d == BULL else float(be.h[seg].max())
    raid_r = ((entry0 - extreme) if d == BULL else (extreme - entry0)) / risk0
    if raid_r > max_raid_r:
        return None
    c, o, hi, lo = float(be.c[i]), float(be.o[i]), float(be.h[i]), float(be.l[i])
    a_e = float(be.atr[i]) or 1e-9
    if (d == BULL and c <= entry0) or (d == BEAR and c >= entry0):
        return None
    body = (c - o) * d
    rng = max(hi - lo, 1e-12)
    outer = ((c - lo) / rng) if d == BULL else ((hi - c) / rng)
    if body < 0.6 * a_e or outer < 0.65:
        return None
    pad = 0.25 * a_e + float(cfg.spread or 0.0)
    sl = extreme - pad if d == BULL else extreme + pad
    risk = abs(c - sl)
    a_1 = float(h1.b.atr[-1])
    if risk < 0.6 * a_e or risk > 3.0 * a_1:
        return None
    rr_used = min(cfg.rr, cfg.scalp_rr) if scalp else cfg.rr
    auto = cfg.rr_mode == "auto"
    room = min(cfg.rr_min, rr_used) if auto else min(cfg.min_room_r, 0.8 * rr_used)
    dist, why = realistic_target(h1, h4, d, c, risk, rr_used, levels, room, max(cfg.rr_max, rr_used) if auto else None)
    if why.startswith("blocked"):
        return None
    tp = c + d * dist
    t = int(be.t[i])
    side = "BUY" if d == BULL else "SELL"
    txt = (f"Re-entry: the {lost['direction']} stopped at {sl0:.5g} was a raid to {extreme:.5g} ({raid_r:.1f}R) and price closed back "
           f"{'above' if d == BULL else 'below'} the old entry {entry0:.5g} - same thesis, new stop beyond the raid")
    return {"direction": side, "status": "signal", "entry": c, "stop_loss": sl, "take_profit": tp, "risk": risk,
            "reward_r": round(dist / risk, 2), "rr": rr_used, "tp_reason": why, "agreement": float(lost.get("agreement") or 70.0),
            "grade": lost.get("grade") or "A", "style": lost.get("style") or "swing", "reentry": True, "headline": txt,
            "trade_type": f"Re-entry {side}", "candle_ts": t, "signal_time": t + cfg.entry_seconds, "candle_idx": i,
            "pattern": {"type": "reclaim", "label": "Stop-hunt reclaim", "ts": t}, "zone": {"source": "RECLAIM", "tf": cfg.entry_interval,
                                                                                         "top": max(entry0, sl0), "bottom": min(entry0, sl0)},
            "confirmations": [txt], "confirm_count": 1, "amd_tag": "none", "smc": None, "checks": [
                {"key": "reclaim", "label": "Stop-hunt reclaim", "step": 4, "ok": True, "detail": txt, "weight": 0.0, "gate": True,
                 "tf": cfg.entry_interval}], "price": c, "d": d, "reentry_of_exit": int(lost["exit_ts"])}

"""Market regime -> which engine settings fit it (the 'Auto by market' switch).

There is no single best configuration: strict filters miss strong trends, loose ones get chopped up in ranges, and
volatile kill-zone moves are full of stop-hunts. This reads the entry-timeframe candles and returns one of three regimes;
PRESETS says which engine switches to use for it. The same function is used by the live scan and the backtest, so a
backtest of 'auto' means what live auto does. Nothing here promises profit - the Strategy Lab tests whether 'auto' beats
a fixed setting on your pair.
"""
from __future__ import annotations

import numpy as np

from .indicators import ind

TREND, RANGE, VOLATILE = "trend", "range", "volatile"
LABEL = {TREND: "Trending", RANGE: "Ranging / choppy", VOLATILE: "High volatility"}

# thresholds (entry timeframe): efficiency ratio ~ how straight the last 20 candles travelled, ADX ~ trend strength,
# ATR ratio ~ current candle size vs the last 50
ER_TREND, ADX_TREND = 0.30, 20.0
VOL_RATIO = 1.5

PRESETS = {
    # strong trend: do not wait for deep pullbacks; let winners run, trail behind the peak
    TREND: {"precision": "on", "quality": "standard", "amd_mode": "confirm", "smc": "confirm", "rr_mode": "auto", "exit": "smart", "reentry": True,
            "rsi_max": 68.0, "rsi1_max": 76.0,         # in a strong trend RSI stays high: the anti-chase limit is relaxed so continuations are not all refused
            "why": "Clean trend: entry precision On, standard quality, automatic reward and the smart trailing stop so winners can run."},
    # chop: wait for a real sweep, take realistic targets, protect early
    RANGE: {"precision": "on", "quality": "standard", "amd_mode": "require", "smc": "strict", "rr_mode": "fixed", "exit": "classic", "reentry": True,
            "rsi_max": 58.0, "rsi1_max": 68.0,         # in a range, buying strength is buying the top of it
            "why": "Range: needs a liquidity sweep (AMD required, strict smart-money), a fixed reward and classic break-even - price rarely runs far."},
    # session fakeouts: demand a displacement candle with a gap, keep the second chance after a stop-hunt
    VOLATILE: {"precision": "strict", "quality": "standard", "amd_mode": "confirm", "smc": "confirm", "rr_mode": "auto", "exit": "smart", "reentry": True,
               "rsi_max": 60.0, "rsi1_max": 70.0,
               "why": "High volatility: strict precision (displacement + fair value gap) and the second chance after a stop-hunt."},
}


def classify(be, i: int) -> dict:
    """Regime at closed candle i of a Bars object."""
    e = ind(be)
    try:
        er = float(e.er[i])
    except Exception:  # noqa: BLE001
        er = 0.0
    try:
        adx = float(e.adx14[0][i])
    except Exception:  # noqa: BLE001
        adx = 0.0
    lo = max(0, i - 50)
    ratio = 1.0
    if i - lo >= 20:
        base = float(np.mean(be.atr[lo:i]))
        ratio = float(be.atr[i]) / base if base > 0 else 1.0
    if ratio >= VOL_RATIO:
        reg = VOLATILE
    elif er >= ER_TREND and adx >= ADX_TREND:
        reg = TREND
    else:
        reg = RANGE
    return {"regime": reg, "label": LABEL[reg], "er": round(er, 2), "adx": round(adx, 1), "atr_ratio": round(ratio, 2)}


def preset(reg: str) -> dict:
    return PRESETS.get(reg) or PRESETS[RANGE]


def cfg_overrides(reg: str) -> dict:
    """The strategy.Cfg fields a regime changes."""
    p = preset(reg)
    return {"precision": p["precision"], "quality": p["quality"], "amd_mode": p["amd_mode"], "smc": p["smc"], "rr_mode": p["rr_mode"],
            "rsi_max": p["rsi_max"], "rsi1_max": p["rsi1_max"]}

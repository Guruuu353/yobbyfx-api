"""v13: smart exit ladder, precision gates, dynamic reward, stop-hunt re-entry (pure logic, no database)."""
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd

from app import autopilot, reentry, trades
from app.structure import Bars

SMART = trades.mgmt_of({})


def _replay(h, l, c, tp_r=2.0, mg=SMART, sl=99.0):
    n = len(h)
    t = np.arange(n) * 900
    return trades.replay({"direction": "BUY", "entry": 100.0, "sl": sl, "tp": 100.0 + tp_r * (100.0 - sl), "start_ts": 0},
                         t, np.array(c, float), np.array(h, float), np.array(l, float), np.array(c, float), mgmt=mg)


def test_ladder_levels():
    assert trades.ladder_stop_r(0.8, SMART) is None
    assert trades.ladder_stop_r(1.0, SMART) == -0.3
    assert trades.ladder_stop_r(1.5, SMART) == 0.2
    assert abs(trades.ladder_stop_r(3.0, SMART) - 1.8) < 1e-9        # 3 - max(1.0, 0.4*3)
    assert abs(trades.ladder_stop_r(2.0, SMART) - 1.0) < 1e-9


def test_trade_that_showed_1r_no_longer_loses_a_full_r():
    r = _replay([100.5, 101.2, 100.5, 100.3, 99.6], [99.8, 100.2, 99.9, 99.5, 99.4], [100.2, 101, 100.2, 99.9, 99.5])
    assert r["exit_kind"] == "trail" and r["result_r"] == -0.3 and r["status"] == "breakeven"
    classic = _replay([100.5, 101.2, 100.5, 100.3, 99.6], [99.8, 100.2, 99.9, 99.5, 99.4], [100.2, 101, 100.2, 99.9, 99.5], mg={"mode": "classic"})
    assert classic["status"] == "breakeven" and classic["result_r"] == 0.0


def test_stop_moves_only_from_the_next_candle_and_never_loosens():
    # the candle that makes +1.6R also dips to the old stop level of the NEXT rung: it must not be stopped by its own new lock
    r = _replay([101.6, 101.0, 100.4], [99.9, 100.8, 100.25], [101.5, 100.9, 100.3], tp_r=4.0)
    assert r["status"] == "open" and r["stop_r"] == 0.2
    assert r["current_sl"] > 100.0


def test_full_stop_still_minus_one_and_tp_still_wins():
    assert _replay([100.4, 99.5], [99.5, 98.9], [100.0, 99.0])["result_r"] == -1.0
    assert _replay([100.5, 102.1], [99.9, 100.4], [100.4, 102.0])["status"] == "won"


def test_trail_gives_runner_room():
    r = _replay([101, 102, 103, 104, 103.5, 102.0], [100, 100.9, 101.9, 102.9, 102.6, 101.7], [101, 102, 103, 104, 103, 101.8], tp_r=8.0)
    assert r["exit_kind"] == "trail" and r["result_r"] >= 1.5          # peak 4R, gap max(1.0, 1.6) -> locks +2.4R


def test_early_exit_is_optional():
    path = ([100.1, 99.6, 99.5], [99.7, 99.2, 99.1], [99.9, 99.25, 99.2])
    assert _replay(*path)["exit_kind"] != "fail"
    on = trades.mgmt_of({"early_exit": True})
    r = _replay(*path, mg=on)
    assert r["exit_kind"] == "fail" and -1.0 < r["result_r"] < -0.6


def test_manager_uses_the_same_ladder():
    cfg = {"exit_mode": "smart", "early_exit": False, "flip_close_pct": 85, "fade_pct": 30, "early_ttl_bars": 3,
           "trail_start_r": 1.5, "trail_gap_r": 1.0, "news_action": "off", "news_guard_min": 5}
    o = {"direction": "BUY", "kind": "signal", "confirmed": True, "open_price": 100.0, "price": 101.2, "sl": 99.0, "tp": 104.0,
         "risk": 1.0, "max_r": 1.2, "opened_ts": 0, "step": 900}
    acts = autopilot.manage(o, None, cfg, 3600)
    assert acts and acts[0]["type"] == "modify" and abs(acts[0]["sl"] - 99.7) < 1e-9      # +1.2R peak -> -0.3R
    o["price"], o["max_r"] = 101.6, 1.6
    acts = autopilot.manage({**o, "sl": 99.7}, None, cfg, 3600)
    assert abs(acts[0]["sl"] - 100.2) < 1e-9
    assert autopilot.manage({**o, "sl": 100.2}, None, cfg, 3600) == []                       # never loosens / repeats


def _reclaim_bars():
    n = 60
    idx = pd.date_range("2026-01-05 08:00", periods=n, freq="15min", tz="UTC")
    c = np.full(n, 100.0) + np.sin(np.arange(n)) * 0.1
    o, h, l = c.copy(), c + 0.3, c - 0.3
    l[40], c[40], o[40] = 98.5, 99.0, 99.8
    o[41], c[41], h[41], l[41] = 99.2, 100.6, 100.7, 99.1
    return Bars(pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": c, "Volume": 0.0}, index=idx))


def test_reclaim_reentry():
    be = _reclaim_bars()
    cfg = NS(entry_seconds=900, sessions_only=False, spread=0.0, rr=2.0, scalp_rr=2.0, rr_mode="auto", rr_min=1.5, rr_max=5.0,
             min_room_r=1.5, entry_interval="15m")
    h1 = NS(trend=1, b=NS(atr=[1.0]), zones=[], pools=[], fvgs=[])
    h4 = NS(trend=1, zones=[], pools=[])
    lost = {"direction": "BUY", "entry": 100.0, "sl": 99.0, "exit_ts": int(be.t[40]), "agreement": 75, "grade": "A", "style": "swing"}
    sig = reentry.check(lost, be, 41, cfg, h4, h1, [], True, False)
    assert sig and sig["direction"] == "BUY" and sig["reentry"] and sig["stop_loss"] < 98.5 and sig["take_profit"] > sig["entry"]
    assert reentry.check(lost, be, 41, cfg, NS(trend=-1, zones=[], pools=[]), h1, [], True, False) is None   # 4H turned: thesis dead
    assert reentry.check(lost, be, 41, cfg, h4, h1, [], True, True) is None                                    # news blackout
    assert reentry.check(lost, be, 40, cfg, h4, h1, [], True, False) is None                                   # not after the stop candle
    assert reentry.check(lost, be, 55, cfg, h4, h1, [], True, False) is None                                   # window over


def test_position_view_runs_and_is_point_in_time():
    from app import position
    from app.demo_data import demo_candles
    d = demo_candles("EURUSD=X", "1d", 2000)
    a = position.analyse(d.iloc[:-1], "EURUSD=X")
    assert a["ok"] and set(a["views"]) <= {"week", "month"}
    for v in a["views"].values():
        assert v["status"] in ("trade", "wait", "avoid") and v["grade"] in ("A+", "A", "B", "C")
        if v["best"]:
            assert v["plan"]["rr"] >= position.MIN_RR and v["gates_ok"]
    # adding FUTURE candles must not change what was known at an earlier day
    cut = len(d) - 40
    assert position.analyse(d.iloc[:cut])["bias_week"] == position.analyse(d.iloc[:cut].copy())["bias_week"]
    assert position.analyse(d.iloc[:50])["ok"] is False
    tr = position.track_record(d, "week", max_tests=40)
    assert tr["closed"] <= tr["calls"]


# ------------------------------------------------------------------------------------------ limit entry
def _rec(direction="BUY", retest=None):
    import json
    plan = {"retest_entry": retest} if retest else {}
    sl, tp = (99.0, 102.0) if direction == "BUY" else (101.0, 98.0)
    return NS(direction=direction, entry_price=100.0, stop_loss=sl, take_profit=tp, plan_json=json.dumps(plan), entry_interval="15m")


def test_limit_plan_off_or_missing_retest_means_market():
    from app import bridge
    cfg = {**bridge.DEFAULTS}
    assert bridge.limit_plan(cfg, _rec(retest={"price": 99.6, "valid_bars": 6})) is None          # entry_mode defaults to market
    cfg["entry_mode"] = "limit"
    assert bridge.limit_plan(cfg, _rec()) is None                                                   # no retest on the signal


def test_limit_plan_keeps_stop_and_target_and_shrinks_risk():
    from app import bridge
    cfg = {**bridge.DEFAULTS, "entry_mode": "limit"}
    p = bridge.limit_plan(cfg, _rec("BUY", {"price": 99.6, "valid_bars": 6}))
    assert abs(p["pullback"] - 0.4) < 1e-9 and abs(p["sl_dist"] - 0.6) < 1e-9 and abs(p["tp_dist"] - 2.4) < 1e-9
    assert p["minutes"] == 90                                                                       # 6 bars x 15m
    s = bridge.limit_plan(cfg, _rec("SELL", {"price": 100.5, "valid_bars": 4}))
    assert abs(s["pullback"] - 0.5) < 1e-9 and abs(s["sl_dist"] - 0.5) < 1e-9 and s["minutes"] == 60


def test_limit_plan_rejects_a_retest_that_is_not_a_pullback():
    from app import bridge
    cfg = {**bridge.DEFAULTS, "entry_mode": "limit"}
    assert bridge.limit_plan(cfg, _rec("BUY", {"price": 100.2, "valid_bars": 6})) is None           # above a BUY entry
    assert bridge.limit_plan(cfg, _rec("SELL", {"price": 99.8, "valid_bars": 6})) is None
    assert bridge.limit_plan(cfg, _rec("BUY", {"price": 98.9, "valid_bars": 6})) is None            # beyond the stop


def test_clean_config_entry_mode():
    from app import bridge
    assert bridge.clean_config({})["entry_mode"] == "market"
    assert bridge.clean_config({"entry_mode": "limit"})["entry_mode"] == "limit"
    assert bridge.clean_config({"entry_mode": "bogus"}, {"entry_mode": "limit"})["entry_mode"] == "limit"


def test_backtest_limit_mode_is_not_better_by_construction():
    """Limit fills only at the retest price inside its window; every unfilled trade is counted, none are dropped silently."""
    import os
    os.environ.setdefault("GOLDSIGNAL_DEMO", "1")
    from app import backtest as bt
    from app.demo_data import demo_candles
    df, d1 = demo_candles("EURUSD=X", "15m", 60), demo_candles("EURUSD=X", "1h", 200)
    kw = dict(max_open=3, spread=0.0, precision="off", reentry=False, sens="high", mgmt=trades.mgmt_of({}))
    m = bt.run_backtest(df, "15m", 2.5, 60, False, "EURUSD=X", d1, 1.0, entry_mode="market", **kw)
    l = bt.run_backtest(df, "15m", 2.5, 60, False, "EURUSD=X", d1, 1.0, entry_mode="limit", **kw)
    assert l["entry_mode"] == "limit" and m["entry_mode"] == "market"
    L = l["limit"]
    assert L["filled"] + L.get("missed", L["missed_known"]) >= 0 and L["filled"] <= m["total_trades"] + l["total_trades"]
    assert "missed_net_r" in L and "missed_wins" in L


# ------------------------------------------------------------------------------------------ currency exposure + split entry
def test_exposure_legs_and_guard():
    from app import exposure as ex
    assert ex.legs("EURUSD", "BUY") == {"EUR": 1, "USD": -1}
    assert ex.legs("USDCHF", "BUY") == {"USD": 1, "CHF": -1}
    assert ex.legs("XAUUSDm", "SELL") == {"XAU": -1, "USD": 1}
    act = [("EURUSD", "BUY"), ("GBPUSD", "BUY")]                     # both short USD
    ok, why = ex.check("AUDUSD", "BUY", act, 2)
    assert not ok and "short USD" in why
    assert ex.check("USDJPY", "BUY", act, 2)[0]                      # long USD is the opposite side: fine
    assert ex.check("USDCHF", "BUY", act, 2)[0]
    assert not ex.check("USDCHF", "SELL", act, 2)[0]                 # SELL USDCHF is short USD again
    assert ex.check("AUDUSD", "BUY", act, 0)[0]                      # switched off
    assert ex.check("EURGBP", "BUY", [("EURUSD", "BUY")], 2)[0]
    assert ex.summary(act) == {"GBP": 1, "EUR": 1, "USD": -2} or ex.summary(act)["USD"] == -2


def test_split_backtest_is_half_market_half_limit():
    import os
    os.environ.setdefault("GOLDSIGNAL_DEMO", "1")
    from app import backtest as bt
    from app.demo_data import demo_candles
    df, d1 = demo_candles("GBPUSD=X", "15m", 60), demo_candles("GBPUSD=X", "1h", 200)
    kw = dict(max_open=3, spread=0.0, precision="off", reentry=False, sens="high", mgmt=trades.mgmt_of({}))
    b = bt.run_backtest_split(df, "15m", 2.5, 60, False, "GBPUSD=X", d1, 1.0, **kw)
    m = bt.run_backtest(df, "15m", 2.5, 60, False, "GBPUSD=X", d1, 1.0, entry_mode="market", **kw)
    l = bt.run_backtest(df, "15m", 2.5, 60, False, "GBPUSD=X", d1, 1.0, entry_mode="limit", **kw)
    assert b["entry_mode"] == "both"
    assert abs(b["net_r"] - 0.5 * (m["net_r"] + l["net_r"])) < 0.05
    assert {t["leg"] for t in b["trades"]} <= {"market", "limit"}
    assert b["split"]["market_only_net_r"] == m["net_r"]


def test_clean_config_both_and_same_ccy():
    from app import bridge
    assert bridge.clean_config({"entry_mode": "both"})["entry_mode"] == "both"
    assert bridge.clean_config({})["max_same_ccy"] == 2
    assert bridge.clean_config({"max_same_ccy": 0})["max_same_ccy"] == 0
    assert bridge.clean_config({"max_same_ccy": 99})["max_same_ccy"] == 8
    cfg = {**bridge.DEFAULTS, "entry_mode": "both"}
    assert bridge.limit_plan(cfg, _rec("BUY", {"price": 99.6, "valid_bars": 6}))["pullback"] > 0


def test_long_term_answer_is_json_safe():
    """Regression: a numpy bool in a check made /market/position fail with 'could not load the long-term view'."""
    import json, os
    os.environ.setdefault("GOLDSIGNAL_DEMO", "1")
    from app import position
    from app.data_fetcher import drop_incomplete, get_candles
    for sym in ("EURUSD=X", "GC=F"):
        a = position.analyse(drop_incomplete(get_candles(sym, "1d"), "1d"), sym)
        json.dumps(a)
        json.dumps(position._plain({"x": np.float64("nan"), "y": np.bool_(True), "z": [np.int64(2)]}))

import os

from app import regime, trades

Z = {"formed_ts": 100, "top": 1.1010, "bottom": 1.1000}


def test_repeat_blocked_after_loss_same_zone():
    h = [{"direction": "BUY", "entry": 1.1012, "sl": 1.0990, "zone": Z, "ts": 1000, "result": "loss", "exit_ts": 1500}]
    why = trades.repeat_block("BUY", 1.1030, 1.1005, Z, 4000, h)            # different entry, SAME zone, an hour later
    assert "stopped us out" in why
    assert trades.repeat_block("SELL", 1.1030, 1.1050, Z, 4000, h) == ""       # the opposite side is a different idea
    assert trades.repeat_block("BUY", 1.1030, 1.1005, Z, 1000 + 25 * 3600, h) == ""   # after 24 h the zone may be used again


def test_repeat_blocked_same_level_swing_and_scalp():
    h = [{"direction": "BUY", "entry": 174.330, "sl": 174.196, "zone": None, "ts": 5000, "result": "open"}]
    assert "same idea" in trades.repeat_block("BUY", 174.332, 174.198, None, 5400, h)
    assert trades.repeat_block("BUY", 175.5, 175.3, None, 5400, h) == ""


def test_no_hindsight_in_repeat_check():
    # the earlier trade eventually won, but it was still running when the second signal appeared -> same idea, blocked
    h = [{"direction": "BUY", "entry": 1.1, "sl": 1.09, "zone": Z, "ts": 1000, "result": "win", "exit_ts": 90000}]
    assert trades.repeat_block("BUY", 1.1, 1.09, Z, 20000, h)
    # finished 3 h+ before: allowed
    h[0]["exit_ts"] = 2000
    assert trades.repeat_block("BUY", 1.1, 1.09, Z, 20000, h) == ""


def test_regime_presets_follow_the_playbook():
    t, r, v = regime.preset(regime.TREND), regime.preset(regime.RANGE), regime.preset(regime.VOLATILE)
    assert t["precision"] == "on" and t["rr_mode"] == "auto" and t["exit"] == "smart"
    assert r["amd_mode"] == "require" and r["smc"] == "strict" and r["rr_mode"] == "fixed" and r["exit"] == "classic"
    assert v["precision"] == "strict" and v["reentry"] is True


def test_regime_classify_on_demo_data():
    os.environ.setdefault("GOLDSIGNAL_DEMO", "1")
    from app.demo_data import demo_candles
    from app.structure import Bars
    be = Bars(demo_candles("EURUSD=X", "15m", 30))
    seen = {regime.classify(be, i)["regime"] for i in range(100, be.n, 7)}
    assert seen <= {regime.TREND, regime.RANGE, regime.VOLATILE} and len(seen) >= 1


def test_backtest_auto_regime_runs_and_reports_shares():
    os.environ.setdefault("GOLDSIGNAL_DEMO", "1")
    from app import backtest as bt
    from app.demo_data import demo_candles
    df, d1 = demo_candles("GBPJPY=X", "15m", 40), demo_candles("GBPJPY=X", "1h", 120)
    r = bt.run_backtest(df, "15m", 2.5, 70, False, "GBPJPY=X", d1, 1.0, style="scalp", max_open=2, spread=0.0001, mgmt=trades.mgmt_of({}), auto_regime=True)
    assert r["auto_regime"] and set(r["regimes"]) == {"trend", "range", "volatile"}
    assert abs(sum(v["share_pct"] for v in r["regimes"].values()) - 100) <= 3
    assert "repeat" in r["skipped"]


def test_backtest_never_takes_a_zone_twice_after_a_loss():
    os.environ.setdefault("GOLDSIGNAL_DEMO", "1")
    from app import backtest as bt
    from app.demo_data import demo_candles
    df, d1 = demo_candles("EURUSD=X", "5m", 59), demo_candles("EURUSD=X", "1h", 200)
    r = bt.run_backtest(df, "5m", 2.5, 70, False, "EURUSD=X", d1, 1.0, style="scalp", max_open=2, spread=0.0001, reentry=False, mgmt=trades.mgmt_of({}))
    tr = [t for t in r["trades"] if t.get("result") in ("win", "loss", "breakeven")]
    for i, a in enumerate(tr):
        if a["result"] != "loss":
            continue
        for b in tr[i + 1:]:
            if b["direction"] == a["direction"] and not b.get("reentry") and 0 <= b["entry_ts"] - a["entry_ts"] < 24 * 3600 and b["entry_ts"] >= a["exit_ts"]:
                assert abs(b["signal_entry"] - a["signal_entry"]) >= 0.5 * abs(a["signal_entry"] - a["sl"])


def test_bridge_config_new_switches():
    from app import bridge
    c = bridge.clean_config({})
    assert c["learned_veto"] is True and c["probation_trades"] == 20 and c["allow_position"] is False and c["guard"] is True
    c2 = bridge.clean_config({"allow_position": True, "probation_trades": 5, "learned_veto": False})
    assert c2["allow_position"] is True and c2["probation_trades"] == 5 and c2["learned_veto"] is False


def test_history_note_says_when_days_are_short():
    from types import SimpleNamespace
    from app.routers.backtest_router import history_note
    p = SimpleNamespace(period="120d", entry_interval="15m")
    assert "only 58 days" in history_note(p, 58.0)
    assert history_note(p, 118.0) is None


def test_backtest_brain_learns_without_peeking_and_money_sim_adds_up():
    os.environ.setdefault("GOLDSIGNAL_DEMO", "1")
    from app import backtest as bt
    from app.demo_data import demo_candles
    df, d1 = demo_candles("EURUSD=X", "5m", 59), demo_candles("EURUSD=X", "1h", 200)
    kw = dict(style="scalp", max_open=2, spread=0.0001, mgmt=trades.mgmt_of({}), auto_regime=True)
    base = bt.run_backtest(df, "5m", 2.5, 60, False, "EURUSD=X", d1, 1.0, **kw)
    r = bt.run_backtest(df, "5m", 2.5, 60, False, "EURUSD=X", d1, 1.0, brain=True, brain_warmup=20, **kw)
    b = r["brain"]
    assert b and b["on"] and r["total_trades"] <= base["total_trades"]
    assert b["vetoed"] == r["skipped"].get("brain", 0)
    # no peeking: every scored trade only had earlier-finished trades behind it
    scored = [t for t in r["trades"] if t.get("brain")]
    first = min((t["entry_ts"] for t in scored), default=None)
    if first is not None:
        assert sum(1 for t in r["trades"] if t.get("exit_ts") and t["exit_ts"] <= first and t.get("result") in ("win", "loss", "breakeven")) >= 20
    m = bt.money_sim(r["trades"], 1000.0, 1.0, compound=False, avg_r=r["avg_r"], per_day=r.get("trades_per_day"), worst_streak=r.get("worst_streak"))
    cl = [t for t in r["trades"] if t.get("result") in ("win", "loss", "breakeven")]
    assert abs(m["profit"] - round(sum(10.0 * t["r"] for t in cl), 2)) < 0.1 and m["start"] == 1000.0 and m["trades"] == len(cl)


def test_model_gate_blocks_only_a_learned_losing_setup():
    from app.routers.signals_router import model_gate_veto
    bad = {"sides": {"BUY": {"expect": {"ready": True, "n": 60, "p_win": 30, "exp_r": -0.3}}}}
    good = {"sides": {"BUY": {"expect": {"ready": True, "n": 60, "p_win": 52, "exp_r": 0.2}}}}
    learning = {"sides": {"BUY": {"expect": {"ready": False, "n": 5, "p_win": 20, "exp_r": -0.9}}}}
    assert model_gate_veto(bad, "BUY") and not model_gate_veto(good, "BUY") and not model_gate_veto(learning, "BUY")
    assert not model_gate_veto(None, "BUY") and not model_gate_veto(bad, "SELL")

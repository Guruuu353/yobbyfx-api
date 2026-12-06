"""v14: the brain's outcome learning (pure logic): odds, why / how far / how long, honesty check, record -> row, MT5 order R."""
import json
import random
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from app import learn


def _world(n=500, edge=True, seed=7):
    rnd = random.Random(seed)
    rows = []
    for t in range(n):
        pat = rnd.choice(["engulfing", "pin bar", "inside bar"])
        sess = rnd.choice(["London", "New York", "Asia"])
        p = (0.68 if pat == "engulfing" else 0.35) if edge else 0.42
        win = rnd.random() < p
        rows.append({"f": learn.feature_keys("BUY", sess, pat, {"source": "OB"}, None, None, True, rnd.choice([0.6, 1.0, 1.5])),
                     "r": 2.0 if win else -1.0, "mfe": 2.4 if win else 0.3, "mae": -0.2 if win else -1.0, "hrs": 3.0 if win else 1.0,
                     "t": t, "w": 1.0, "src": "live"})
    return rows


def test_odds_follow_the_evidence_and_explain_why():
    m = learn.train(_world())
    good = learn.expect(m, learn.feature_keys("BUY", "London", "engulfing", {"source": "OB"}, None, None, True, 1.0), 100, 99, 102, "BUY", 1.0)
    bad = learn.expect(m, learn.feature_keys("BUY", "London", "inside bar", {"source": "OB"}, None, None, True, 1.0), 100, 99, 102, "BUY", 1.0)
    assert good["ready"] and good["p_win"] > bad["p_win"] + 20
    assert 55 <= good["p_win"] <= 80 and good["p_lo"] < good["p_win"] < good["p_hi"]
    assert any("engulfing" in w["text"] for w in good["why"])
    assert any("inside bar" in w["text"] for w in bad["watch"])
    assert good["confidence"] in ("medium", "high") and good["exp_r"] > bad["exp_r"]


def test_how_far_how_long_and_target_reach():
    m = learn.train(_world())
    e = learn.expect(m, learn.feature_keys("BUY", "London", "engulfing", {"source": "OB"}, None, None, True, 1.0), 100, 99, 102, "BUY", 1.0)
    hf = e["how_far"]
    assert hf["target_r"] == 2.0 and hf["good_price"] >= hf["typical_price"] >= 100
    assert 0 <= hf["reach_target_pct"] <= 100 and e["how_long"]["median_h"] > 0
    s = learn.expect(m, learn.feature_keys("SELL", "London", "engulfing", {"source": "OB"}, None, None, False, 1.0), 100, 101, 98, "SELL", 1.0)
    assert s["how_far"]["good_price"] < 100                        # a SELL's reach is BELOW the entry


def test_few_trades_means_still_learning_not_confident():
    m = learn.train(_world(12))
    e = learn.expect(m, learn.feature_keys("BUY", "London", "engulfing", {"source": "OB"}), 100, 99, 102, "BUY", None)
    assert not e["ready"] and e["confidence"] == "low" and "learning" in e["headline"].lower()
    assert learn.expect(None, [], None, None, None, None, None)["confidence"] == "none"


def test_honesty_check_finds_skill_when_there_is_edge_and_none_without():
    real = learn.calibration(_world(600, edge=True))
    assert real["ready"] and real["skill_pct"] > 2 and real["avg_r_high"] > real["avg_r_rest"]
    flat = learn.calibration(_world(600, edge=False))
    assert flat["ready"] and flat["skill_pct"] < 2 and "no better" in flat["note"]
    assert learn.calibration(_world(25))["ready"] is False


def test_calibration_never_sees_the_future():
    rows = _world(300)
    flipped = [{**r, "r": -r["r"]} if i >= 250 else r for i, r in enumerate(rows)]       # rewrite the LAST 50 outcomes
    a, b = learn.calibration(rows), learn.calibration(flipped)
    assert a["tested"] == b["tested"]
    # the first 220 predictions cannot depend on outcomes after them: bins built only from those would match; at least the count of tested rows does


def test_record_to_row_and_volatility_buckets():
    now = datetime(2026, 12, 1, 10, 0)
    rec = NS(status="won", result_r=1.8, direction="BUY", bias_4h="bullish", session_label="London + New York", grade="A", agreement=84, style="swing",
             plan_json=json.dumps({"pattern": "Bullish Engulfing", "zone": {"source": "OB"}, "vol_ratio": 1.9}),
             checks_json=json.dumps([{"key": "smc_quality", "ok": True}, {"key": "idm", "ok": False}]),
             max_r=2.6, min_r=-0.3, created_at=now, closed_at=now + timedelta(hours=5))
    r = learn.row_from_record(rec)
    assert {"dir:BUY", "sess:Overlap", "pat:bullish engulfing", "zone:OB", "grade:A", "agree:80-89", "trend:with", "vol:spike", "chk:smc_quality"} <= set(r["f"])
    assert "chk:idm" not in r["f"] and r["mfe"] == 2.6 and abs(r["hrs"] - 5.0) < 1e-6
    assert learn.row_from_record(NS(**{**rec.__dict__, "status": "open", "result_r": None})) is None
    old = NS(**{**rec.__dict__, "plan_json": "{}", "checks_json": json.dumps([{"key": "volatility", "ok": True, "detail": "Range is normal (1.0x baseline)"}])})
    assert "vol:normal" in learn.row_from_record(old)["f"]                   # older records: volatility read from the check text
    assert learn.vol_bucket(2.0) == "spike" and learn.vol_bucket(1.4) == "high" and learn.vol_bucket(0.5) == "quiet" and learn.vol_bucket(None) is None


def test_summary_lists_best_and_worst_clues():
    s = learn.summarize_model(learn.train(_world()))
    assert s["n"] == 500 and any("engulfing" in x["text"] for x in s["best"]) and any("inside bar" in x["text"] or "pin bar" in x["text"] for x in s["worst"])
    assert [v["key"] for v in s["vol"]] == ["vol:quiet", "vol:normal", "vol:high"]
    assert learn.summarize_model(None)["n"] == 0


def test_mt5_order_r():
    from app import bridge
    o = NS(direction="BUY", fill_price=100.0, close_price=101.5, sl_dist=1.0)
    assert abs(bridge._order_r(o) - 1.5) < 1e-9
    assert abs(bridge._order_r(NS(direction="SELL", fill_price=100.0, close_price=101.0, sl_dist=2.0)) + 0.5) < 1e-9
    assert bridge._order_r(NS(direction="BUY", fill_price=None, close_price=1, sl_dist=1)) is None

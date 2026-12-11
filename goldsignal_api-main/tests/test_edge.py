import random

from app import edge, learn


def _tr(i, r, grade="A", agr=80, ex="stop", hunted=False):
    return {"entry_ts": i * 900, "r": r, "result": "win" if r > 0.05 else "loss", "grade": grade, "agreement": agr, "exit_kind": ex, "hunted": hunted}


def test_grade_table_says_score_does_not_predict():
    rnd = random.Random(1)
    tr = [_tr(i, 2.0 if rnd.random() < 0.3 else -1.0, grade=rnd.choice(["A+", "A", "B"]), agr=rnd.randint(60, 95)) for i in range(300)]
    g = edge.grade_table(tr)
    assert {x["bucket"] for x in g["grades"]} == {"A+", "A", "B"} and abs(g["rank_corr"]) < 0.2 and "does not predict" in g["note"] or g["rank_corr"] < 0


def test_hunt_stats():
    tr = [_tr(i, -1.0, hunted=(i % 4 == 0)) for i in range(40)]
    h = edge.hunt_stats(tr)
    assert h["stops"] == 40 and h["hunted"] == 10 and h["pct"] == 25.0


def _rows(n, informative, seed=3):
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        good = rnd.random() < 0.5
        f = ["dir:BUY", "reg:trend" if good else "reg:range"] if informative else ["dir:BUY", "reg:" + rnd.choice(["trend", "range"])]
        win = rnd.random() < (0.6 if good else 0.2) if informative else rnd.random() < 0.35
        out.append({"f": f, "r": 2.0 if win else -1.0, "t": i})
    return out


def test_walk_forward_finds_a_real_edge_and_rejects_noise():
    real = edge.walk_forward(_rows(600, True))
    assert real["ready"] and real["validated"] and real["kept"]["avg_r"] > real["rest"]["avg_r"]
    noise = edge.walk_forward(_rows(600, False))
    assert noise["ready"] and not noise["validated"]


def test_walk_forward_needs_enough_trades():
    assert edge.walk_forward(_rows(30, True))["ready"] is False


def test_condition_table_flags_unstable_clues():
    rows = [{"f": ["x:a"], "r": 1.0 if i < 30 else -1.0, "t": i} for i in range(60)]     # great in the first half, awful in the second
    c = edge.condition_table(rows)
    assert all(not x["stable"] for x in c["best"] + c["worst"] if x["clue"] == "x:a")


def test_bt_extra_buckets():
    t = {"reward_r": 2.5, "amd": "accum", "smc": {"fresh": True, "disp": False},
         "feat": {"reg": "trend", "with_h4": True, "with_h1": False, "risk_atr": 1.0, "atr_ratio": 1.4, "adx": 30, "dow": 4, "pair": "EURUSD=X"}}
    f = learn.bt_extra(t)
    assert {"reg:trend", "h4:with", "h1:not", "stop:normal", "atr:hot", "adx:strong", "rr:2to3", "dow:fri", "pair:EURUSD", "smc:fresh"} <= set(f)


def test_veto_list_helps_when_a_bad_clue_is_real_and_not_when_it_is_noise():
    rnd = random.Random(9)

    def rows(real):
        out = []
        for i in range(500):
            bad = rnd.random() < 0.25
            win = rnd.random() < ((0.15 if bad else 0.45) if real else 0.35)
            out.append({"f": ["dir:BUY", "pair:GBPUSD" if bad else "pair:AUDUSD"], "r": 2.0 if win else -1.0, "t": i})
        return out
    v = edge.veto_test(rows(True))
    assert v["ready"] and v["avoid"] and v["avoid"][0]["clue"] == "pair:GBPUSD" and v["improves"] and v["kept"]["avg_r"] > v["all"]["avg_r"]
    assert not edge.veto_test(rows(False))["validated"]
    assert edge.veto_test(rows(True)[:40])["ready"] is False


def test_proven_list_needs_a_consistent_winner_and_rejects_noise():
    rnd = random.Random(4)

    def rows(real):
        out = []
        for i in range(500):
            good = rnd.random() < 0.25
            win = rnd.random() < ((0.55 if good else 0.30) if real else 0.35)
            out.append({"f": ["dir:BUY", "pair:AUDUSD" if good else "pair:GBPUSD"], "r": 2.0 if win else -1.0, "t": i})
        return out
    v = edge.proven_test(rows(True))
    assert v["ready"] and v["good"] and v["good"][0]["clue"] == "pair:AUDUSD" and v["improves"]
    assert not edge.proven_test(rows(False))["validated"]
    assert all(g["clue"] != "dir:BUY" for g in v["good"])            # present in every trade: too broad

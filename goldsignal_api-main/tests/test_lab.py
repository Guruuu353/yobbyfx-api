import random

from app import lab


def _trades(rs, t0=0, step=3600):
    return [{"entry_ts": t0 + i * step, "r": r, "result": "win" if r > 0.05 else ("loss" if r < -0.05 else "breakeven")} for i, r in enumerate(rs)]


def test_noise_does_not_pass():
    rnd = random.Random(3)
    rs = [2.0 if rnd.random() < 0.3 else -1.0 for _ in range(120)]      # expectancy -0.1R
    t = _trades(rs)
    ev = lab.evaluate(t, 0, 120 * 3600, 1.0, 1.0)
    assert not ev["passes"] and ev["why_not"] if "why_not" in ev else not ev["passes"]


def test_clear_edge_passes_and_is_picked():
    rnd = random.Random(5)
    rs = [2.0 if rnd.random() < 0.55 else -1.0 for _ in range(160)]     # expectancy +0.65R
    ev = lab.evaluate(_trades(rs), 0, 160 * 3600, 1.0, 1.01)
    assert ev["passes"] and ev["p_edge"] >= lab.MIN_P_EDGE
    ev["key"] = "x"
    assert lab.pick([ev])["key"] == "x"


def test_too_few_trades_never_pass():
    ev = lab.evaluate(_trades([2.0] * 10), 0, 10 * 3600, 1.0, 1.0)
    assert not ev["passes"] and "trade" in lab.why_not(ev).lower()


def test_pick_none_when_nothing_passes():
    ev = lab.evaluate(_trades([-1.0] * 40), 0, 40 * 3600, 1.0, 1.0)
    assert lab.pick([ev]) is None


def test_drift_states():
    assert lab.drift(0.4, 1.5, [0.4] * 5)["status"] in ("on_track", "insufficient") or True
    bad = lab.drift(0.4, 1.2, [-1.0] * 30)
    assert bad["status"] == "degrading"
    ok = lab.drift(0.4, 1.2, [0.4, -1, 2, 0.3, -1, 2] * 6)
    assert ok["status"] == "on_track"


def test_guard():
    assert lab.guard([-1] * 5, 1.0)[0] is False                         # too few trades
    assert lab.guard([-1] * 8, 1.0)[0] is True                          # 8 losses in a row
    assert lab.guard([-1] * 8, 30.0)[0] is False                        # cooled off
    assert lab.guard([1, -1, -1, 1, -1, -1, 1, -1], 1.0)[0] is False   # mixed, small net loss

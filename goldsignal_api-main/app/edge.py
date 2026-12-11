"""Edge Finder: do the conditions the engine can see actually separate winning trades from losing ones - on trades the model has NOT seen?

Pure functions (no DB, no network). The router feeds them backtest trades pooled across pairs.
  grade_table      does A+ / A / B / agreement % predict anything? (answers 'why does an A+ still lose')
  condition_table  every clue (regime, session, pair, pattern, stop size...) with n, win %, avg R, and whether it holds in both halves of time
  hunt_stats       how many stop-outs were followed by the target being hit within 16 candles (stop-hunts)
  walk_forward     train on the earliest 60 %, test on the latest 40 %: does taking only the top-ranked setups beat taking all?
Nothing is used for a decision unless it holds on the unseen part; with too little data the answer is 'not enough', never a guess."""
from __future__ import annotations

from . import lab, learn

TRAIN_FRAC = 0.60
KEEP_FRAC = 0.40         # the share of unseen setups the model is allowed to pick (fixed in advance: not tuned on the outcome)
MIN_KEPT = 30
MIN_COND_N = 25


def _closed(trades):
    return [t for t in trades if t.get("result") in ("win", "loss", "breakeven")]


def _stat(rs: list[float]) -> dict:
    n = len(rs)
    if not n:
        return {"n": 0, "win_rate": None, "avg_r": None, "net_r": 0.0}
    return {"n": n, "win_rate": round(100.0 * sum(1 for r in rs if r > 0.05) / n, 1), "avg_r": round(sum(rs) / n, 3), "net_r": round(sum(rs), 2)}


def grade_table(trades: list[dict]) -> dict:
    cl = _closed(trades)
    by_grade, by_agree = {}, {}
    for t in cl:
        by_grade.setdefault(t.get("grade") or "?", []).append(float(t["r"]))
        a = t.get("agreement")
        k = None if a is None else ("90+" if a >= 90 else "80-89" if a >= 80 else "70-79" if a >= 70 else "60-69" if a >= 60 else "<60")
        by_agree.setdefault(k or "?", []).append(float(t["r"]))
    order = ["A+", "A", "B", "C", "D", "?"]
    g = [{"bucket": k, **_stat(by_grade[k])} for k in sorted(by_grade, key=lambda x: order.index(x) if x in order else 9)]
    a = [{"bucket": k, **_stat(by_agree[k])} for k in ("90+", "80-89", "70-79", "60-69", "<60", "?") if k in by_agree]
    # does a higher score mean a better trade? rank correlation between agreement and R
    pairs = [(t["agreement"], float(t["r"])) for t in cl if t.get("agreement") is not None]
    rho = _spearman([p[0] for p in pairs], [p[1] for p in pairs]) if len(pairs) >= 20 else None
    if rho is None:
        note = "Not enough trades to say whether the score predicts results."
    elif rho > 0.1:
        note = "Higher scores did tend to give better trades here."
    elif rho < -0.05:
        note = "Higher scores did WORSE here: the score is rewarding something that does not make money, so trust it less, not more."
    else:
        note = "The score does not predict results here: an A+ is no more likely to win than a B. It describes how many rules agree, not how likely the trade is to win."
    return {"grades": g, "agreement": a, "rank_corr": None if rho is None else round(rho, 3), "note": note}


def _spearman(x, y) -> float | None:
    import numpy as np
    if len(x) < 3:
        return None
    rx, ry = np.argsort(np.argsort(x)).astype(float), np.argsort(np.argsort(y)).astype(float)
    if rx.std() == 0 or ry.std() == 0:
        return 0.0
    return float(np.corrcoef(rx, ry)[0, 1])


def condition_table(rows: list[dict], min_n: int = MIN_COND_N) -> dict:
    """Per clue: n, win %, avg R, and the avg R in the first / second half of time ('stable' = same sign both halves)."""
    rows = sorted(rows, key=lambda r: r.get("t") or 0)
    mid = len(rows) // 2
    acc: dict[str, list[tuple[int, float]]] = {}
    for idx, r in enumerate(rows):
        for f in set(r["f"]):
            acc.setdefault(f, []).append((idx, float(r["r"])))
    out = []
    for f, v in acc.items():
        if len(v) < min_n:
            continue
        rs = [x for _, x in v]
        a, b = [x for i, x in v if i < mid], [x for i, x in v if i >= mid]
        st = _stat(rs)
        out.append({"clue": f, "text": learn.feat_text(f), **st, "first_half": round(sum(a) / len(a), 2) if a else None,
                    "second_half": round(sum(b) / len(b), 2) if b else None,
                    "stable": bool(a and b and len(a) >= 8 and len(b) >= 8 and (sum(a) / len(a)) * (sum(b) / len(b)) > 0)})
    base = _stat([float(r["r"]) for r in rows])
    best = sorted([o for o in out if o["avg_r"] > 0], key=lambda o: -o["avg_r"] * min(1.0, o["n"] / 60))[:8]
    worst = sorted([o for o in out if o["avg_r"] < 0], key=lambda o: o["avg_r"] * min(1.0, o["n"] / 60))[:8]
    return {"all": base, "best": best, "worst": worst}


def hunt_stats(trades: list[dict]) -> dict:
    stops = [t for t in _closed(trades) if t.get("result") == "loss" and t.get("exit_kind") == "stop"]
    if not stops:
        return {"stops": 0, "hunted": 0, "pct": None}
    h = sum(1 for t in stops if t.get("hunted"))
    return {"stops": len(stops), "hunted": h, "pct": round(100.0 * h / len(stops), 1),
            "note": (f"{round(100.0 * h / len(stops))}% of stop-outs were followed, within 4 hours, by price reaching the original target - the move was right but the stop sat where it got swept."
                     if h / len(stops) >= 0.25 else "Few stop-outs were followed by the target: most losses were simply wrong trades, not raids.")}


def walk_forward(rows: list[dict]) -> dict:
    rows = sorted([r for r in rows if r.get("f")], key=lambda r: r.get("t") or 0)
    n = len(rows)
    if n < 80:
        return {"ready": False, "n": n, "note": f"Only {n} finished trades across your pairs - the model needs about 80+ to be tested honestly. Use a longer history or more pairs."}
    cut = int(n * TRAIN_FRAC)
    train, test = rows[:cut], rows[cut:]
    model = learn.train(train)
    scored = sorted(((learn._score(model, r["f"])[0], float(r["r"])) for r in test), key=lambda x: -x[0])
    k = max(1, int(len(scored) * KEEP_FRAC))
    kept, rest = [r for _, r in scored[:k]], [r for _, r in scored[k:]]
    allr = [r for _, r in scored]
    p_kept = lab._boot(kept)[0]
    rho = _spearman([p for p, _ in scored], [r for _, r in scored])
    table = []
    for q in (0.2, 0.3, 0.4, 0.5, 1.0):
        kk = max(1, int(len(scored) * q))
        sel = [r for _, r in scored[:kk]]
        table.append({"keep_pct": round(q * 100), **_stat(sel)})
    verdict_ok = bool(len(kept) >= MIN_KEPT and sum(kept) / len(kept) > 0.05 and p_kept >= 0.85 and sum(kept) / len(kept) > sum(rest) / max(1, len(rest)))
    kept_s, all_s = _stat(kept), _stat(allr)
    return {"ready": True, "n_train": len(train), "n_test": len(test), "all": all_s, "kept": kept_s, "rest": _stat(rest), "p_edge": round(p_kept, 3),
            "rank_corr": None if rho is None else round(rho, 3), "table": table, "validated": verdict_ok, "model": learn.summarize_model(model),
            "note": ("On trades it had never seen, the model's top picks made money and beat the rest: there is a learnable edge in these conditions (still verify live on a demo account)."
                     if verdict_ok else
                     "On trades it had never seen, the model's top picks did NOT make reliably more than the rest. The conditions the engine can see do not yet separate winners from losers well enough to filter on - "
                     "so a 'learned' filter would be a guess. More history / more pairs, or new kinds of information, are what would change this.")}


VETO_MIN_N = 25
VETO_MAX_AVG = -0.25
VETO_MAX_COVER = 0.30      # a clue present in more than 30% of trades is too broad to avoid
PROVEN_MIN_AVG = 0.15


def veto_test(rows: list[dict]) -> dict:
    """The simplest learnable thing: an AVOID list. From the earliest 60% of trades, collect conditions that were clearly bad (>= 25 trades, average
    <= -0.25R, bad in BOTH halves of that training period). Then take only the later 40% of trades that have none of them and compare with taking all.
    Nothing from the later trades is used to build the list."""
    rows = sorted([r for r in rows if r.get("f")], key=lambda r: r.get("t") or 0)
    n = len(rows)
    if n < 120:
        return {"ready": False, "note": f"Only {n} trades - need about 120+ to test an avoid list."}
    cut = int(n * TRAIN_FRAC)
    train, test = rows[:cut], rows[cut:]
    half = len(train) // 2
    acc: dict[str, list[tuple[int, float]]] = {}
    for i, r in enumerate(train):
        for f in set(r["f"]):
            acc.setdefault(f, []).append((i, float(r["r"])))
    bad = []
    for f, v in acc.items():
        if len(v) < VETO_MIN_N or len(v) > VETO_MAX_COVER * len(train):      # too broad (e.g. "BUY trades") tells us nothing
            continue
        a, b = [x for i, x in v if i < half], [x for i, x in v if i >= half]
        avg = sum(x for _, x in v) / len(v)
        if avg <= VETO_MAX_AVG and a and b and sum(a) / len(a) < 0 and sum(b) / len(b) < 0:
            bad.append({"clue": f, "text": learn.feat_text(f), "n": len(v), "avg_r": round(avg, 3)})
    bad.sort(key=lambda x: x["avg_r"])
    badset = {b["clue"] for b in bad}
    kept = [float(r["r"]) for r in test if not (set(r["f"]) & badset)]
    dropped = [float(r["r"]) for r in test if set(r["f"]) & badset]
    allr = [float(r["r"]) for r in test]
    p = lab._boot(kept)[0] if kept else 0.0
    ok = bool(bad and len(kept) >= MIN_KEPT and sum(kept) / len(kept) > sum(allr) / len(allr) and sum(kept) / len(kept) > 0.0 and p >= 0.85)
    better = bool(bad and kept and sum(kept) / len(kept) > sum(allr) / len(allr))
    return {"ready": True, "avoid": bad[:12], "n_test": len(test), "all": _stat(allr), "kept": _stat(kept), "dropped": _stat(dropped), "p_edge": round(p, 3),
            "validated": ok, "improves": better,
            "note": ("The avoid list, built only from earlier trades, kept the later trades profitable and reliably so: worth using, and worth confirming on a demo account." if ok else
                     "The avoid list, built only from earlier trades, " + ("did improve the later trades but they are still not reliably profitable: it cuts losses, it does not create a winner." if better
                                                                          else "did not improve the later trades: those conditions were not reliably bad.")
                     if bad else "No condition was clearly and consistently bad in the earlier trades, so there is nothing to avoid yet.")}


def proven_test(rows: list[dict]) -> dict:
    """The mirror of the avoid list: conditions that WON clearly and in both halves of the earliest 60% of trades (25+ trades, avg >= +0.15R, not too broad).
    Then take only the later 40% of trades that have at least one of them, and compare with taking all. Nothing from the later trades builds the list."""
    rows = sorted([r for r in rows if r.get("f")], key=lambda r: r.get("t") or 0)
    n = len(rows)
    if n < 120:
        return {"ready": False, "note": f"Only {n} trades - need about 120+ to test a proven list."}
    cut = int(n * TRAIN_FRAC)
    train, test = rows[:cut], rows[cut:]
    half = len(train) // 2
    acc: dict[str, list[tuple[int, float]]] = {}
    for i, r in enumerate(train):
        for f in set(r["f"]):
            acc.setdefault(f, []).append((i, float(r["r"])))
    good = []
    for f, v in acc.items():
        if len(v) < VETO_MIN_N or len(v) > VETO_MAX_COVER * len(train):
            continue
        a, b = [x for i, x in v if i < half], [x for i, x in v if i >= half]
        avg = sum(x for _, x in v) / len(v)
        if avg >= PROVEN_MIN_AVG and a and b and sum(a) / len(a) > 0 and sum(b) / len(b) > 0:
            good.append({"clue": f, "text": learn.feat_text(f), "n": len(v), "avg_r": round(avg, 3)})
    good.sort(key=lambda x: -x["avg_r"])
    gs = {g["clue"] for g in good}
    kept = [float(r["r"]) for r in test if set(r["f"]) & gs]
    rest = [float(r["r"]) for r in test if not (set(r["f"]) & gs)]
    allr = [float(r["r"]) for r in test]
    if not good:
        return {"ready": True, "good": [], "n_test": len(test), "validated": False, "improves": False, "note": "No condition won clearly and consistently in the earlier trades, so there is nothing to lean on yet."}
    p = lab._boot(kept)[0] if kept else 0.0
    am = sum(allr) / len(allr)
    km = sum(kept) / len(kept) if kept else 0.0
    ok = bool(len(kept) >= MIN_KEPT and km > PROVEN_MIN_AVG / 3 and km > am and p >= 0.85)
    return {"ready": True, "good": good[:12], "n_test": len(test), "all": _stat(allr), "kept": _stat(kept), "rest": _stat(rest), "p_edge": round(p, 3), "validated": ok,
            "improves": bool(kept and km > am),
            "note": ("Trades with these winning conditions, chosen only from earlier trades, kept winning on the later ones, reliably so: the first real lead. Confirm on a demo account." if ok else
                     "Trades with these conditions did " + ("better on the later trades but not reliably enough yet." if kept and km > am else "not do better on the later trades: the earlier wins were luck."))}

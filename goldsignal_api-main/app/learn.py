"""
The brain's memory of OUTCOMES (pure functions - no database, no network; `learn_db.py` feeds them).

Pattern memory (brain.py) asks "what did price do after a candle like this". This module asks the question that matters for money:
"when we took a setup that looked like this, how did the TRADE end" - using every closed signal of the user (including the ones the
catch-up scan found late) and, optionally, the trades of a backtest on the stored candles ("teach from history").

What it produces for one setup (see `expect`):
  * odds        a calibrated chance that the trade ends in profit, with a +/- range and a confidence label (sample size)
  * why         the features that pushed the odds up / down, each with its own record ("engulfing at an OB: 64% of 22")
  * how far     how far price usually runs in your favour (typical / good case, in R and in price) and how often it reached the plan target
  * how long    median / slow-case time to resolve
  * volatility  the current range vs normal and how trades in that regime ended
and `calibration` checks the odds themselves, walk-forward: every row is predicted from the rows BEFORE it only, then compared with what
happened. If the odds have no skill over "always say the average", the brain says so instead of pretending.

Method (deliberately simple so it can be explained): per-feature shrunk win rates (Beta prior toward the overall rate), combined in
log-odds with a 1/sqrt(k) damping because the features overlap (a naive sum would count the same evidence twice).
"""
from __future__ import annotations

import math
import re

GOOD_R = 0.15                 # a trade "worked" when it finished at least this far in profit (a scratch at ~0R is not a win)
PRIOR_K = 8.0                 # strength of the pull toward the overall rate: a feature seen 8 times counts half its own record
MIN_FEAT_N = 5                # a feature needs this many (weighted) trades before it may speak
MIN_ENOUGH = 30               # below this the odds are shown as "learning" only


# ------------------------------------------------------------------------------------------ features
def _session(label) -> str:
    s = str(label or "").lower()
    if "overlap" in s or ("london" in s and ("new york" in s or " ny" in s or "+" in s)):
        return "Overlap"
    if s == "ny":
        return "New York"
    if "london" in s:
        return "London"
    if "new york" in s or s.startswith("ny"):
        return "New York"
    if "asia" in s or "tokyo" in s or "sydney" in s:
        return "Asia"
    return "Other"


def vol_bucket(ratio) -> str | None:
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        return None
    return "spike" if r >= 1.8 else "high" if r >= 1.3 else "quiet" if r <= 0.7 else "normal"


def agree_bucket(a) -> str | None:
    try:
        a = float(a)
    except (TypeError, ValueError):
        return None
    return "90+" if a >= 90 else "80-89" if a >= 80 else "70-79" if a >= 70 else "<70"


def _zone_src(z) -> str | None:
    if isinstance(z, dict):
        return z.get("source") or z.get("type")
    return str(z) if z else None


def feature_keys(direction=None, session=None, pattern=None, zone=None, grade=None, agreement=None, with_trend=None,
                 vol_ratio=None, style=None, checks=None) -> list[str]:
    f: list[str] = []
    if direction in ("BUY", "SELL"):
        f.append(f"dir:{direction}")
    if session:
        f.append(f"sess:{_session(session)}")
    if pattern:
        f.append(f"pat:{str(pattern).lower()[:28]}")
    zs = _zone_src(zone)
    if zs:
        f.append(f"zone:{str(zs).upper()[:12]}")
    if grade:
        f.append(f"grade:{grade}")
    ab = agree_bucket(agreement)
    if ab:
        f.append(f"agree:{ab}")
    if with_trend is not None:
        f.append("trend:with" if with_trend else "trend:counter")
    vb = vol_bucket(vol_ratio)
    if vb:
        f.append(f"vol:{vb}")
    if style:
        f.append(f"style:{style}")
    for c in checks or []:
        if isinstance(c, dict) and c.get("ok") is True and c.get("key") and c["key"] not in ("session",):
            f.append(f"chk:{c['key']}")
    return f


def _jl(s, default):
    import json
    try:
        v = json.loads(s) if isinstance(s, str) else s
        return v if v is not None else default
    except (TypeError, ValueError):
        return default


def row_from_record(rec, weight: float = 1.0, src: str = "live") -> dict | None:
    """A closed SignalRecord -> a training row. None when it has not finished or has no result."""
    if getattr(rec, "status", None) not in ("won", "lost", "breakeven") or rec.result_r is None:
        return None
    plan = _jl(getattr(rec, "plan_json", None), {}) or {}
    checks = _jl(getattr(rec, "checks_json", None), []) or []
    vr = plan.get("vol_ratio")
    if vr is None:                                              # older records: the volatility check carries "x baseline" in its text
        for c in checks:
            if isinstance(c, dict) and c.get("key") == "volatility":
                m = re.search(r"([0-9.]+)x", str(c.get("detail") or ""))
                vr = float(m.group(1)) if m else None
    wt = None
    if rec.bias_4h in ("bullish", "bearish"):
        wt = (rec.direction == "BUY") == (rec.bias_4h == "bullish")
    hrs = None
    if getattr(rec, "closed_at", None) and getattr(rec, "created_at", None):
        hrs = max(0.0, (rec.closed_at - rec.created_at).total_seconds() / 3600.0)
    t = int(rec.created_at.timestamp()) if getattr(rec, "created_at", None) else 0
    return {"f": feature_keys(rec.direction, rec.session_label, plan.get("pattern"), plan.get("zone"), rec.grade, rec.agreement, wt, vr,
                              rec.style, checks),
            "r": float(rec.result_r), "mfe": float(rec.max_r) if rec.max_r is not None else None,
            "mae": float(rec.min_r) if rec.min_r is not None else None, "hrs": hrs, "t": t, "w": weight, "src": src}


def bt_extra(t: dict) -> list[str]:
    """Extra clues a backtest trade carries (the conditions when it was taken). Bucketed so a clue means something with ~100 trades."""
    f = t.get("feat") or {}
    out: list[str] = []
    if not f:
        return out
    out.append("reg:" + str(f.get("reg")))
    out.append("h4:" + ("with" if f.get("with_h4") else "not"))
    out.append("h1:" + ("with" if f.get("with_h1") else "not"))
    ra = f.get("risk_atr")
    if ra is not None:
        out.append("stop:" + ("tight" if ra < 0.8 else "normal" if ra <= 1.6 else "wide"))
    ar = f.get("atr_ratio")
    if ar is not None:
        out.append("atr:" + ("quiet" if ar < 0.8 else "normal" if ar < 1.3 else "hot"))
    adx = f.get("adx")
    if adx is not None:
        out.append("adx:" + ("weak" if adx < 18 else "mid" if adx < 28 else "strong"))
    rr = t.get("reward_r")
    if rr is not None:
        out.append("rr:" + ("lt2" if rr < 2 else "2to3" if rr < 3 else "3plus"))
    if f.get("dow") is not None:
        out.append("dow:" + ("mon-tue" if f["dow"] < 2 else "wed-thu" if f["dow"] < 4 else "fri"))
    if f.get("pair"):
        out.append("pair:" + str(f["pair"]).replace("=X", ""))
    if t.get("amd"):
        out.append("amd:" + str(t["amd"])[:14])
    for k, v in (t.get("smc") or {}).items():
        if v is True:
            out.append("smc:" + k)
    return out


def feats_for_bt(t: dict) -> list[str]:
    """The clues of a backtest trade candidate. Everything here is known at the moment of the signal (no outcome)."""
    return feature_keys(t.get("direction"), t.get("session"), t.get("pattern"), t.get("zone"), t.get("grade"), t.get("agreement"),
                        None, None, t.get("style")) + bt_extra(t)


def row_from_bt(t: dict, step_s: int, weight: float = 0.5) -> dict | None:
    """A backtest trade -> a training row (weighted below live ones: in-sample, no broker friction)."""
    if t.get("result") not in ("win", "loss", "breakeven"):
        return None
    return {"f": feats_for_bt(t),
            "r": float(t.get("r", 0.0)), "mfe": float(t["max_r"]) if t.get("max_r") is not None else None,
            "mae": float(t["min_r"]) if t.get("min_r") is not None else None,
            "hrs": (t["bars_held"] * step_s / 3600.0) if t.get("bars_held") else None, "t": int(t.get("entry_ts") or 0),
            "w": weight, "src": "history"}


# ------------------------------------------------------------------------------------------ the model
def _logit(p: float) -> float:
    p = min(0.995, max(0.005, p))
    return math.log(p / (1 - p))


def _sig(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _empty() -> dict:
    return {"n": 0.0, "good": 0.0, "sum_r": 0.0, "feats": {}, "rows": 0, "live": 0, "hist": 0}


def _add(m: dict, row: dict) -> None:
    w = float(row.get("w", 1.0))
    good = 1.0 if row["r"] > GOOD_R else 0.0
    m["n"] += w
    m["good"] += w * good
    m["sum_r"] += w * row["r"]
    m["rows"] += 1
    m["live" if row.get("src") == "live" else "hist"] += 1
    for k in row["f"]:
        a = m["feats"].setdefault(k, [0.0, 0.0, 0.0])
        a[0] += w
        a[1] += w * good
        a[2] += w * row["r"]


LAMBDA = 10.0                  # ridge strength (in trade-weight units): a clue must earn its coefficient with evidence


def _fit(rows: list[dict], vocab: list[str]) -> tuple[float, list[float], float, list[float]]:
    """Weighted logistic regression for 'worked' and ridge regression for R on the one-hot clues. -> (b0, b, c0, c)."""
    import numpy as np
    d = len(vocab)
    idx = {k: j for j, k in enumerate(vocab)}
    X = np.zeros((len(rows), d + 1))
    X[:, 0] = 1.0
    for i, r in enumerate(rows):
        for k in r["f"]:
            j = idx.get(k)
            if j is not None:
                X[i, j + 1] = 1.0
    w = np.array([float(r.get("w", 1.0)) for r in rows])
    y = np.array([1.0 if r["r"] > GOOD_R else 0.0 for r in rows])
    rr = np.clip(np.array([r["r"] for r in rows]), -3.0, 6.0)
    pen = np.eye(d + 1) * LAMBDA
    pen[0, 0] = 0.0
    beta = np.zeros(d + 1)
    beta[0] = _logit((float((w * y).sum()) + 1.0) / (float(w.sum()) + 2.0))
    for _ in range(25):
        z = np.clip(X @ beta, -12, 12)
        p = 1.0 / (1.0 + np.exp(-z))
        g = X.T @ (w * (y - p)) - pen @ beta
        H = (X * (w * p * (1 - p))[:, None]).T @ X + pen + 1e-6 * np.eye(d + 1)
        step = np.linalg.solve(H, g)
        beta += step
        if float(np.abs(step).max()) < 1e-5:
            break
    A = (X * w[:, None]).T @ X + pen + 1e-6 * np.eye(d + 1)
    gam = np.linalg.solve(A, X.T @ (w * rr))
    return float(beta[0]), [float(x) for x in beta[1:]], float(gam[0]), [float(x) for x in gam[1:]]


def _fit_model(m: dict, rows: list[dict]) -> None:
    vocab = sorted(k for k, a in m["feats"].items() if a[0] >= MIN_FEAT_N)
    m["vocab"] = vocab
    if m["n"] >= 10 and vocab:
        try:
            m["b0"], m["coef"], m["c0"], m["rcoef"] = _fit(rows, vocab)
            return
        except Exception:  # noqa: BLE001 - a singular fit must never take the brain down: fall back to the plain rates
            pass
    m["b0"], m["coef"], m["c0"], m["rcoef"] = _logit(m["base_rate"]), [0.0] * len(vocab), m["base_r"], [0.0] * len(vocab)


def train(rows: list[dict]) -> dict:
    m = _empty()
    for r in rows:
        _add(m, r)
    m["base_rate"] = (m["good"] + 1.0) / (m["n"] + 2.0)
    m["base_r"] = m["sum_r"] / m["n"] if m["n"] else 0.0
    mfe = sorted(r["mfe"] for r in rows if r.get("mfe") is not None)
    mfe_win = sorted(r["mfe"] for r in rows if r.get("mfe") is not None and r["r"] > GOOD_R)
    hrs = sorted(r["hrs"] for r in rows if r.get("hrs") is not None and r["hrs"] > 0)
    m["mfe"], m["mfe_win"], m["hrs"] = mfe, mfe_win, hrs
    _fit_model(m, rows)
    return m


def _q(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    return xs[min(len(xs) - 1, max(0, int(round(q * (len(xs) - 1)))))]


def _score(m: dict, feats: list[str]) -> tuple[float, float, list[dict], int]:
    """-> (win probability, expected R, the clues that spoke, how many). Uses the fitted coefficients; clues the model never saw are ignored."""
    idx = m.get("_idx")
    if idx is None:
        idx = m["_idx"] = {k: j for j, k in enumerate(m.get("vocab", []))}
    z, er, used = m["b0"], m["c0"], []
    for k in dict.fromkeys(feats):
        j = idx.get(k)
        if j is None:
            continue
        a = m["feats"][k]
        z += m["coef"][j]
        er += m["rcoef"][j]
        used.append({"key": k, "n": round(a[0], 1), "rate": round(100 * a[1] / a[0], 1), "lift": m["coef"][j], "r": m["rcoef"][j],
                     "avg_r": round(a[2] / a[0], 2)})
    return _sig(z), er, used, len(used)


FEAT_TEXT = {"dir": "{v} trades", "sess": "{v} session", "pat": "the {v} trigger", "zone": "entries from a {v} zone",
             "grade": "grade {v}", "agree": "agreement {v}%", "trend": "{v}-trend trades", "vol": "{v} volatility", "style": "{v} style",
             "chk": "when '{v}' passes", "reg": "a {v} market", "h4": "{v} the 4H direction", "h1": "{v} the 1H direction", "stop": "a {v} stop",
             "atr": "{v} candle size", "adx": "{v} trend strength (ADX)", "rr": "reward {v} R", "dow": "{v} days", "pair": "{v}", "amd": "AMD: {v}",
             "smc": "smart-money: {v}"}


def feat_text(key: str) -> str:
    k, _, v = key.partition(":")
    if k == "trend":
        v = "with the 4H" if v == "with" else "against the 4H"
        return f"trades {v}"
    return FEAT_TEXT.get(k, "{v}").format(v=v.replace("_", " "))


def expect(m: dict | None, feats: list[str], entry: float | None = None, stop: float | None = None, target: float | None = None,
           direction: str | None = None, vol_ratio: float | None = None) -> dict:
    """What to expect from a setup with these features. `m` from train(); entry/stop/target are the plan's prices."""
    if not m or m["n"] < 1:
        return {"ready": False, "n": 0, "confidence": "none", "headline": "The brain has no closed trades to learn from yet - it will start "
                "scoring once signals finish (or press Teach from history).", "why": [], "watch": []}
    p, er, used, k = _score(m, feats)
    n = m["n"]
    nf = sorted(u["n"] for u in used)
    n_eff = nf[len(nf) // 2] if nf else n
    se = math.sqrt(max(p * (1 - p), 0.05) / max(n_eff, 4.0))
    lo, hi = max(0.02, p - 1.64 * se), min(0.98, p + 1.64 * se)
    conf = "low" if n < MIN_ENOUGH else "medium" if n < 120 else "high"
    if k == 0:
        conf = "low"
    pos = sorted((u for u in used if u["lift"] > 0.08), key=lambda u: -u["lift"])[:3]
    neg = sorted((u for u in used if u["lift"] < -0.08), key=lambda u: u["lift"])[:2]
    base_pct = round(100 * m["base_rate"])

    def line(u):
        return {"key": u["key"], "text": f"{feat_text(u['key'])}: {u['rate']:.0f}% worked ({u['n']:.0f} trades, average {u['avg_r']:+.2f}R) vs {base_pct}% overall",
                "lift": round(u["lift"], 2)}

    mfe, mfe_win, hrs = m.get("mfe") or [], m.get("mfe_win") or [], m.get("hrs") or []
    risk = abs(entry - stop) if (entry is not None and stop is not None) else None
    sgn = 1 if direction == "BUY" else -1
    typ, good = _q(mfe, 0.5), _q(mfe, 0.75)
    far = {"typical_r": None if typ is None else round(typ, 2), "good_r": None if good is None else round(good, 2),
           "winner_median_r": None if not mfe_win else round(_q(mfe_win, 0.5), 2), "n": len(mfe)}
    if risk and entry is not None and direction:
        if typ is not None:
            far["typical_price"] = entry + sgn * typ * risk
        if good is not None:
            far["good_price"] = entry + sgn * good * risk
        if target is not None:
            need = abs(target - entry) / risk
            far["target_r"] = round(need, 2)
            far["reach_target_pct"] = round(100.0 * sum(1 for x in mfe if x >= need) / len(mfe)) if len(mfe) >= 10 else None
    how_long = {"median_h": None if not hrs else round(_q(hrs, 0.5), 1), "slow_h": None if not hrs else round(_q(hrs, 0.8), 1), "n": len(hrs)}
    vb = vol_bucket(vol_ratio)
    vol = {"ratio": None if vol_ratio is None else round(float(vol_ratio), 2), "bucket": vb, "note": None}
    if vb:
        a = m["feats"].get(f"vol:{vb}")
        if a and a[0] >= MIN_FEAT_N:
            vol["note"] = (f"{vb.capitalize()} volatility now: {100 * a[1] / a[0]:.0f}% of {a[0]:.0f} past trades in this regime worked "
                           f"(average {a[2] / a[0]:+.2f}R) vs {base_pct}% overall")
        elif vb in ("high", "spike"):
            vol["note"] = "Ranges are wide now: stops are wider than usual and candles less reliable"
        elif vb == "quiet":
            vol["note"] = "Ranges are small now: moves can be slow and targets far"
    ready = n >= MIN_ENOUGH and k > 0
    pct = round(100 * p)
    verdict = ("strong" if p >= 0.6 and er > 0.15 else "decent" if p >= 0.5 and er > 0 else "weak" if p < 0.4 or er < -0.1 else "mixed")
    head = (f"About {pct}% of similar trades worked (range {round(100 * lo)}-{round(100 * hi)}%), average {er:+.2f}R" if ready else
            f"Still learning ({n:.0f} closed trades, {k} usable clues) - odds {pct}% are a rough guide only")
    return {"ready": ready, "p_win": pct, "p_lo": round(100 * lo), "p_hi": round(100 * hi), "exp_r": round(er, 2), "base_rate": base_pct,
            "confidence": conf, "n": round(n), "n_live": m["live"], "n_hist": m["hist"], "clues": k, "verdict": verdict,
            "why": [line(u) for u in pos], "watch": [line(u) for u in neg], "how_far": far, "how_long": how_long, "volatility": vol,
            "headline": head}


# ------------------------------------------------------------------------------------------ honesty check
def calibration(rows: list[dict], warmup: int = 30, bins=(0.0, 0.4, 0.5, 0.6, 1.01)) -> dict:
    """Walk-forward: each row is predicted from EARLIER rows only (the model is refitted every few rows). Compares the predicted odds with
    what happened and with a model that always answers with the running average (Brier skill > 0 means the clues add information)."""
    rows = sorted(rows, key=lambda r: r.get("t") or 0)[-1500:]
    pred, base, out = [], [], []
    every = max(15, len(rows) // 25)
    model, fitted_at = None, -1
    for idx, r in enumerate(rows):
        if idx >= warmup:
            if model is None or idx - fitted_at >= every:
                model, fitted_at = train(rows[:idx]), idx
            p, _, _, _ = _score(model, r["f"])
            y = 1.0 if r["r"] > GOOD_R else 0.0
            pred.append((p, y, r["r"]))
            base.append((model["base_rate"], y))
    if len(pred) < 20:
        return {"ready": False, "tested": len(pred), "note": "Not enough closed trades yet to test the odds (needs about 50)."}
    brier = sum((p - y) ** 2 for p, y, _ in pred) / len(pred)
    brier0 = sum((p - y) ** 2 for p, y in base) / len(base)
    for a, b in zip(bins[:-1], bins[1:]):
        sel = [(p, y, r) for p, y, r in pred if a <= p < b]
        if sel:
            out.append({"from": round(100 * a), "to": round(100 * min(b, 1.0)), "n": len(sel), "said": round(100 * sum(p for p, _, _ in sel) / len(sel)),
                        "actual": round(100 * sum(y for _, y, _ in sel) / len(sel)), "avg_r": round(sum(r for _, _, r in sel) / len(sel), 2)})
    skill = 1.0 - brier / brier0 if brier0 > 0 else 0.0
    top = [r for p, _, r in pred if p >= 0.55]
    rest = [r for p, _, r in pred if p < 0.55]
    return {"ready": True, "tested": len(pred), "brier": round(brier, 4), "brier_baseline": round(brier0, 4), "skill_pct": round(100 * skill, 1),
            "bins": out, "avg_r_high": round(sum(top) / len(top), 2) if top else None, "n_high": len(top),
            "avg_r_rest": round(sum(rest) / len(rest), 2) if rest else None, "n_rest": len(rest),
            "note": ("The odds beat 'always say the average' on trades they had not seen: they carry real information."
                     if skill > 0.02 else "On trades they had not seen, the odds were no better than quoting the average: treat them as context, not as a filter.")}


# ------------------------------------------------------------------------------------------------ what it has learned, for the page
def summarize_model(m: dict | None, min_n: int = 8) -> dict:
    """The model in words and numbers: strongest and weakest clues, and how each volatility regime / session ended."""
    if not m or m["n"] <= 0:
        return {"n": 0, "live": 0, "hist": 0, "best": [], "worst": [], "vol": [], "sessions": []}
    base, base_r = m["good"] / m["n"], m["sum_r"] / m["n"]
    out = []
    for k, a in m["feats"].items():
        if a[0] < min_n or k.startswith("dir:") and False:
            continue
        rate = a[1] / a[0]
        p = (a[1] + PRIOR_K * ((m["good"] + 1) / (m["n"] + 2))) / (a[0] + PRIOR_K)
        j = (m.get("_idx") or {k2: j2 for j2, k2 in enumerate(m.get("vocab", []))}).get(k)
        lift = m["coef"][j] if (j is not None and m.get("coef")) else _logit(p) - _logit((m["good"] + 1) / (m["n"] + 2))
        out.append({"key": k, "text": feat_text(k), "n": round(a[0]), "rate": round(100 * rate), "avg_r": round(a[2] / a[0], 2), "lift": round(lift, 2)})
    out.sort(key=lambda x: -x["lift"])

    def table(prefix, order=None):
        rows = [x for x in out if x["key"].startswith(prefix)]
        if order:
            rows.sort(key=lambda x: order.index(x["key"].split(":")[1]) if x["key"].split(":")[1] in order else 99)
        return rows
    return {"n": round(m["n"]), "live": m["live"], "hist": m["hist"], "base_rate": round(100 * base), "avg_r": round(base_r, 2),
            "best": [x for x in out if x["lift"] > 0.1 and not x["key"].startswith("chk:")][:6] + [x for x in out if x["lift"] > 0.1 and x["key"].startswith("chk:")][:3],
            "worst": [x for x in reversed(out) if x["lift"] < -0.1][:6],
            "vol": table("vol:", ["quiet", "normal", "high", "spike"]), "sessions": table("sess:"), "patterns": table("pat:")[:8],
            "mfe_median_r": None if not m.get("mfe") else round(_q(m["mfe"], 0.5), 2), "mfe_good_r": None if not m.get("mfe") else round(_q(m["mfe"], 0.75), 2),
            "median_hours": None if not m.get("hrs") else round(_q(m["hrs"], 0.5), 1)}

"""Strategy Lab: which setting is best supported for a pair, does it beat the market, and is the live account still behaving.

  POST /lab/run            {symbol, interval, period, risk_pct}  -> {job_id}   (parallel backtests of ~10 candidate settings)
  GET  /lab/job/{id}       -> {status, progress, result, error}
  GET  /lab/last?symbol=   the last saved lab result for a pair
  GET  /lab/monitor?symbol live results vs the lab's expectation and vs buy-and-hold
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import auth, lab, models, news as news_mod, schemas, settings as settings_mod, trades as trades_mod
from ..database import SessionLocal, get_db
from . import backtest_router as br

log = logging.getLogger("goldsignal.lab")
router = APIRouter(prefix="/lab", tags=["lab"])
_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lab")
_CTX: dict = {}

_BASE = {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm"}
# (key, label, engine overrides, minimum agreement added). Ordered from "old rules" to "everything": the Lab shows which additions earn their keep.
CANDIDATES = [
    ("old", "Old rules (no precision filters, fixed reward, classic break-even)", {**_BASE, "precision": "off", "rr_mode": "fixed", "exit": "classic", "reentry": False}, 0),
    ("filters", "Precision filters on, fixed reward, classic break-even", {**_BASE, "precision": "on", "rr_mode": "fixed", "exit": "classic", "reentry": False}, 0),
    ("smart", "Precision + smart trailing stop", {**_BASE, "precision": "on", "rr_mode": "fixed", "exit": "smart", "reentry": False}, 0),
    ("auto", "Precision + smart stop + dynamic reward", {**_BASE, "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": False}, 0),
    ("full", "Everything (+ stop-hunt re-entry)", {**_BASE, "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True}, 0),
    ("full80", "Everything, but only agreement +10%", {**_BASE, "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True}, 10),
    ("strict", "Everything with strict precision", {**_BASE, "precision": "strict", "rr_mode": "auto", "exit": "smart", "reentry": True}, 0),
    ("both", "Everything, half market + half limit", {**_BASE, "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True, "entry_mode": "both"}, 0),
    ("autoreg", "AUTO by market (trend / range / volatile each use their own settings)", {**_BASE, "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True, "auto_regime": True}, 0),
    ("brain", "AUTO by market + the brain (learns as it goes, skips trades it expects to lose)", {**_BASE, "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True, "auto_regime": True, "brain": True}, 0),
    ("selective", "Everything + selective quality", {**_BASE, "quality": "selective", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True}, 0),
    ("noamd", "Everything without the AMD rule", {**_BASE, "amd_mode": "off", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True}, 0),
]


class LabIn(BaseModel):
    symbol: str = "EURUSD=X"
    entry_interval: Literal["5m", "15m", "30m"] = "15m"
    period: str = "120d"
    style: Literal["swing", "scalp"] = "swing"
    risk_pct: float = 1.0


def _lab_row(n: int) -> dict:
    c = _CTX
    key, label, eng_full, add = c["rows"][n]
    payload = c["payload"]
    if add:
        payload = payload.model_copy(update={"min_agreement": min(95.0, payload.min_agreement + add)})
    eng = {**br._engine(payload), **{k: v for k, v in eng_full.items() if k not in ("exit", "early")}}
    eng["mgmt"] = trades_mod.mgmt_of({"mode": eng_full.get("exit", "smart"), "early_exit": False})
    r = br._run(payload, c["df"], c["df1"], c["nwin"], eng)
    ev = lab.evaluate(r["trades"], c["t0"], c["t1"], c["p0"], c["p1"], c["risk_pct"])
    ev.update(key=key, label=label, engine=eng_full, min_agreement_add=add, gate_blocks=r.get("gate_blocks"), skipped=r.get("skipped"))
    if not ev["passes"]:
        ev["why_not"] = lab.why_not(ev)
    return ev


def _verdict(best, body, t0, t1) -> str:
    days = round((t1 - t0) / 86400)
    if not best:
        return (f"No setting is supported by the data on {body.symbol} {body.entry_interval} for the last {days} days. Trading it live would be a bet, not a plan: "
                "try another pair or timeframe, or a longer history. (Stored history grows as the app runs.)")
    v = (f"Best supported on {body.symbol}: {best['label']} - {best['trades']} trades, {best['net_r']:+}R, "
         f"{round(100 * best['p_edge'])}% sure the average trade is positive, profitable in {best['pos_folds']} of {lab.FOLDS} periods")
    if best.get("market_pct") is None:
        return v + "."
    if best["beats_market"]:
        return v + f", ahead of buy-and-hold ({best['strategy_pct']:+}% vs {best['market_pct']:+}%)."
    return v + f", but NOT ahead of buy-and-hold ({best['strategy_pct']:+}% vs {best['market_pct']:+}%) - a lower-risk way to be in the market, not a way to beat it."


def _lab_body(db: Session, user_id: int, body: LabIn, progress=None) -> dict:
    payload = schemas.BacktestRequest(symbol=body.symbol, period=body.period, entry_interval=body.entry_interval, style=body.style,
                                      risk_reward=2.5, min_agreement=70.0)
    _, df, df1 = br._prepare(payload)
    t0, t1 = int(df.index[0].timestamp()), int(df.index[-1].timestamp())
    nwin = news_mod.windows(db, body.symbol, t0, t1, level=None)
    _CTX.clear()
    _CTX.update(rows=CANDIDATES, payload=payload, df=df, df1=df1, nwin=nwin, t0=t0, t1=t1, p0=float(df["Close"].iloc[0]), p1=float(df["Close"].iloc[-1]),
                risk_pct=max(0.1, min(5.0, body.risk_pct)))
    rows = br._map_rows(len(CANDIDATES), progress, [c[1] for c in CANDIDATES], fn=_lab_row)
    _CTX.clear()
    best = lab.pick(rows)
    ranked = sorted(rows, key=lambda r: -r["score"])
    res = {"symbol": body.symbol, "interval": body.entry_interval, "style": body.style, "days": round((t1 - t0) / 86400, 1), "risk_pct": body.risk_pct,
           "market_pct": rows[0]["market_pct"], "rows": ranked, "recommended": best["key"] if best else None,
           "bar": {"min_trades": lab.MIN_TRADES, "min_p_edge": lab.MIN_P_EDGE, "min_pos_folds": lab.MIN_POS_FOLDS, "folds": lab.FOLDS},
           "verdict": _verdict(best, body, t0, t1)}
    if best:
        res["settings"] = {k: v for k, v in best["engine"].items() if k in ("precision", "rr_mode", "exit", "reentry", "smc", "amd_mode", "quality", "daily_stop", "entry_mode", "auto_regime")}
        res["settings"]["min_agreement_add"] = best.get("min_agreement_add", 0)
    db.add(models.LabRun(user_id=user_id, symbol=body.symbol, interval=body.entry_interval, recommended=res["recommended"], result_json=json.dumps(res, default=str)))
    db.commit()
    return res


@router.post("/run")
def run(body: LabIn, user: models.User = Depends(auth.get_current_user)):
    with _LOCK:
        now = time.time()
        for k in [k for k, j in _JOBS.items() if now - j["created"] > 3600]:
            _JOBS.pop(k, None)
        if any(j["status"] == "running" for j in _JOBS.values()):
            raise HTTPException(429, "A lab run is already in progress - wait for it to finish.")
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "user_id": user.id, "status": "running", "created": now, "progress": {"done": 0, "total": len(CANDIDATES), "label": "Loading candles"},
               "result": None, "error": None}
        _JOBS[jid] = job

    def progress(done, total, label):
        job["progress"] = {"done": done, "total": total, "label": label}

    def work():
        db = SessionLocal()
        try:
            job["result"] = _lab_body(db, user.id, body, progress)
            job["status"] = "done"
        except Exception as e:  # noqa: BLE001
            log.exception("lab failed")
            job["error"], job["status"] = br._err_text(e), "error"
        finally:
            db.close()
    _POOL.submit(work)
    return {"job_id": jid}


@router.get("/job/{job_id}")
def job(job_id: str, user: models.User = Depends(auth.get_current_user)):
    j = _JOBS.get(job_id)
    if not j or j["user_id"] != user.id:
        raise HTTPException(404, "That lab run is no longer available - start it again.")
    return {"status": j["status"], "progress": j["progress"], "error": j["error"], "result": j["result"] if j["status"] == "done" else None,
            "elapsed": round(time.time() - j["created"])}


def _last(db, user_id: int, symbol: str):
    return (db.query(models.LabRun).filter(models.LabRun.user_id == user_id, models.LabRun.symbol == symbol)
            .order_by(models.LabRun.id.desc()).first())


@router.get("/last")
def last(symbol: str, db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    r = _last(db, user.id, symbol)
    if not r:
        return {"result": None}
    return {"result": json.loads(r.result_json or "{}"), "at": r.created_at.isoformat() + "Z"}


@router.get("/monitor")
def monitor(symbol: str, days: int = 60, db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """Live results of this pair against what the lab expected, and against simply holding the pair over the same days."""
    from ..data_fetcher import DataUnavailable, drop_incomplete, get_candles
    from ..learn import GOOD_R  # noqa: F401 - keeps the 'worked' definition in one place
    from ..utils import utcnow
    cut = utcnow() - timedelta(days=max(7, min(days, 365)))
    recs = (db.query(models.SignalRecord).filter(models.SignalRecord.user_id == user.id, models.SignalRecord.symbol == symbol,
                                                 models.SignalRecord.status.in_(("won", "lost", "breakeven")), models.SignalRecord.closed_at >= cut)
            .order_by(models.SignalRecord.closed_at.asc()).all())
    rs = [float(r.result_r) for r in recs if r.result_r is not None]
    lr = _last(db, user.id, symbol)
    exp = None
    if lr:
        res = json.loads(lr.result_json or "{}")
        pick = next((r for r in res.get("rows", []) if r["key"] == res.get("recommended")), None) or (res.get("rows") or [None])[0]
        if pick:
            exp = {"key": pick["key"], "label": pick["label"], "avg_r": pick["avg_r"], "sd_r": pick["sd_r"], "win_rate": pick["win_rate"],
                   "trades_per_day": pick["trades_per_day"], "passes": pick["passes"], "at": lr.created_at.isoformat() + "Z"}
    d = lab.drift(exp["avg_r"] if exp else None, exp["sd_r"] if exp else None, rs)
    cum, eq = [], 0.0
    for r_, x in zip(recs, rs):
        eq += x
        cum.append({"ts": int(r_.closed_at.timestamp()), "cum_r": round(eq, 2), "expected": round((len(cum) + 1) * exp["avg_r"], 2) if exp else None})
    mkt = None
    try:
        dfd = drop_incomplete(get_candles(symbol, "1d"), "1d")
        if recs and len(dfd):
            first_ts = recs[0].closed_at
            sub = dfd[dfd.index >= first_ts.strftime("%Y-%m-%d")]
            if len(sub) >= 2:
                mkt = round(100.0 * (float(sub["Close"].iloc[-1]) / float(sub["Close"].iloc[0]) - 1.0), 2)
    except (DataUnavailable, Exception):  # noqa: BLE001 - the benchmark is a nice-to-have
        mkt = None
    strat_pct = round(sum(rs) * 1.0, 2)           # 1% risked per trade (the same assumption the lab uses)
    return {"symbol": symbol, "days": days, "live": {"n": len(rs), "net_r": round(sum(rs), 2), "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
                                                   "win_rate": round(100 * sum(1 for x in rs if x > 0.05) / len(rs), 1) if rs else None},
            "expected": exp, "drift": d, "curve": cum[-120:], "strategy_pct": strat_pct, "market_pct": mkt,
            "beats_market": None if mkt is None or not rs else bool(strat_pct > mkt),
            "note": "Live = your finished signals on this pair. Strategy % assumes 1% risked per trade; market % is simply holding the pair over the same days."}


# ------------------------------------------------------------------------------------------------------------- Edge Finder
class EdgeIn(BaseModel):
    symbols: list[str] = []
    entry_interval: Literal["5m", "15m", "30m"] = "15m"
    period: str = "180d"


def _edge_row(n: int) -> dict:
    c = _CTX
    sym, style = c["jobs"][n]
    df, df1, nwin = c["data"][sym]
    from ..data_fetcher import INTERVAL_SECONDS
    from .. import backtest as bt
    step = INTERVAL_SECONDS[c["iv"]]
    kw = {**settings_mod.engine_kwargs(), "precision": "off", "reentry": False, "auto_regime": False}
    kw.pop("mgmt", None)
    r = bt.run_backtest(df, c["iv"], 2.5, 60.0, False, sym, df1, 1.0, style=style, max_open=3 if style == "swing" else 2,
                        spread=round(float(df["Close"].iloc[-1]) * 0.0001, 6), fill="next_open", news_windows=nwin,
                        mgmt=trades_mod.mgmt_of({"mode": "smart", "early_exit": False}), **{k: v for k, v in kw.items() if k != "mgmt"})
    return {"symbol": sym, "style": style, "step": step, "trades": r["trades"], "days": r["days"]}


def _edge_body(db: Session, user_id: int, body: EdgeIn, progress=None) -> dict:
    from .. import bridge as bridge_mod
    from .. import edge, learn
    from ..data_fetcher import drop_incomplete, get_candles, period_days
    syms = [s for s in body.symbols if s][:10] or list(bridge_mod.my_pairs(db, user_id) or list(bridge_mod.KNOWN)[:8])[:10]
    want = period_days(body.period)
    data, notes, used = {}, [], []
    for s in syms:
        try:
            df = drop_incomplete(get_candles(s, body.entry_interval, body.period, live=False), body.entry_interval)
            df1 = drop_incomplete(get_candles(s, "1h", live=False), "1h")
        except Exception as e:  # noqa: BLE001
            notes.append(f"{s}: {br._err_text(e)}")
            continue
        if len(df) and (df.index[-1] - df.index[0]).days > want * 1.05 + 1:
            df = df[df.index >= df.index[-1] - timedelta(days=want)]
        if len(df) < 600:
            notes.append(f"{s}: only {len(df)} candles")
            continue
        t0, t1 = int(df.index[0].timestamp()), int(df.index[-1].timestamp())
        data[s] = (df, df1, news_mod.windows(db, s, t0, t1, level=None))
        used.append(s)
    if not used:
        raise HTTPException(400, "No pair has enough stored candles. " + " ".join(notes))
    jobs = [(s, st) for s in used for st in ("swing", "scalp")]
    _CTX.clear()
    _CTX.update(jobs=jobs, data=data, iv=body.entry_interval)
    res_rows = br._map_rows(len(jobs), progress, [f"{s} {st}" for s, st in jobs], fn=_edge_row)
    _CTX.clear()
    trades_all, rows, per_pair = [], [], {}
    for rr_ in res_rows:
        for t in rr_["trades"]:
            t["pair"] = rr_["symbol"]
            if t.get("result") in ("win", "loss", "breakeven"):
                trades_all.append(t)
                row = learn.row_from_bt(t, rr_["step"], weight=1.0)
                if row:
                    rows.append({k: v for k, v in row.items() if k not in ("w", "src")})
        pp = per_pair.setdefault(rr_["symbol"], {"trades": 0, "net_r": 0.0, "days": rr_["days"]})
        cl = [t for t in rr_["trades"] if t.get("result") in ("win", "loss", "breakeven")]
        pp["trades"] += len(cl)
        pp["net_r"] = round(pp["net_r"] + sum(float(t["r"]) for t in cl), 2)
    out = {"pairs": [{"symbol": k, **v} for k, v in per_pair.items()], "skipped_pairs": notes, "interval": body.entry_interval, "period": body.period,
           "n_trades": len(trades_all), "grade": edge.grade_table(trades_all), "hunt": edge.hunt_stats(trades_all),
           "conditions": edge.condition_table(rows), "walk_forward": edge.walk_forward(rows), "veto": edge.veto_test(rows), "proven": edge.proven_test(rows),
           "basis": "Loose rules (agreement from 60%, precision off) so there are enough trades to learn from; both swing and scalp; costs included."}
    db.add(models.LabRun(user_id=user_id, symbol="EDGE", interval=body.entry_interval, recommended="validated" if out["walk_forward"].get("validated") else None,
                         result_json=json.dumps(out, default=str)))
    db.commit()
    return out


@router.post("/edge/run")
def edge_run(body: EdgeIn, user: models.User = Depends(auth.get_current_user)):
    with _LOCK:
        now = time.time()
        if any(j["status"] == "running" for j in _JOBS.values()):
            raise HTTPException(429, "A lab run is already in progress - wait for it to finish.")
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "user_id": user.id, "status": "running", "created": now, "progress": {"done": 0, "total": 1, "label": "Loading candles"},
               "result": None, "error": None}
        _JOBS[jid] = job

    def progress(done, total, label):
        job["progress"] = {"done": done, "total": total, "label": label}

    def work():
        db = SessionLocal()
        try:
            job["result"] = _edge_body(db, user.id, body, progress)
            job["status"] = "done"
        except HTTPException as e:
            job["error"], job["status"] = str(e.detail), "error"
        except Exception as e:  # noqa: BLE001
            log.exception("edge failed")
            job["error"], job["status"] = br._err_text(e), "error"
        finally:
            db.close()
    _POOL.submit(work)
    return {"job_id": jid}


@router.get("/edge/last")
def edge_last(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    r = _last(db, user.id, "EDGE")
    return {"result": json.loads(r.result_json), "at": r.created_at.isoformat() + "Z"} if r else {"result": None}

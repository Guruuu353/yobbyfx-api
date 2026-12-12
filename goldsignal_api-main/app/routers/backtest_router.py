import json
import os
import logging
import threading
import time
import uuid
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc
from sqlalchemy.orm import Session

from .. import models, schemas, auth, backtest as bt, news as news_mod, settings as settings_mod, trades as trades_mod
from ..data_fetcher import DataUnavailable, drop_incomplete, get_candles
from ..database import SessionLocal, get_db


router = APIRouter(prefix="/backtest", tags=["backtest"])


def _out(r: models.BacktestRun) -> schemas.BacktestOut:
    stats = json.loads(r.stats_json) if r.stats_json else None
    return schemas.BacktestOut(
        id=r.id, symbol=r.symbol, period=r.period, entry_interval=r.entry_interval,
        total_trades=r.total_trades, wins=r.wins, losses=r.losses,
        win_rate=r.win_rate, net_r=r.net_r, avg_r=r.avg_r,
        equity_curve=json.loads(r.equity_curve_json), trades=json.loads(r.trades_json),
        created_at=r.created_at, stats=stats,
    )


def _prepare(payload: schemas.BacktestRequest):
    period = payload.period
    if payload.entry_interval == "1m":
        # Yahoo only serves 1m candles for the trailing ~7 days per request
        try:
            days = int("".join(ch for ch in period if ch.isdigit()) or "999")
        except ValueError:
            days = 999
        if days > 7 or not period.strip().endswith("d"):
            period = "7d"
    try:
        df = get_candles(payload.symbol, payload.entry_interval, period, live=False)
        df1 = get_candles(payload.symbol, "1h", live=False)
    except DataUnavailable as e:
        raise HTTPException(503, detail={"message": str(e), "diagnostics": e.diagnostics})
    df = drop_incomplete(df, payload.entry_interval)
    df1 = drop_incomplete(df1, "1h")
    try:                                   # v14: honour the requested window (the store can hold far more: a '1y' run was silently using 525 days = slower)
        from ..data_fetcher import period_days
        want = period_days(period)
        if len(df) and (df.index[-1] - df.index[0]).days > want * 1.05 + 1:
            df = df[df.index >= df.index[-1] - timedelta(days=want)]
    except ValueError:
        pass
    if len(df) < 600:
        raise HTTPException(400, f"Only {len(df)} bars available - need at least 600 for a meaningful backtest.")
    return period, df, df1


def history_note(payload, days: float) -> str | None:
    """Tell the user when the candles on hand cover fewer days than asked for (Yahoo serves ~59 days of 5m / 15m / 30m; older candles only
    exist if the app has been running and storing them). Without this a '120 day' run silently covers ~59 and looks like 'too few trades'."""
    from ..data_fetcher import period_days
    try:
        want = period_days(payload.period)
    except ValueError:
        return None
    if payload.entry_interval == "1m":
        want = min(want, 7)
    if days >= 0.85 * want:
        return None
    return (f"You asked for {round(want)} days but only {round(days)} days of {payload.entry_interval} candles exist. The free data source serves about 59 days of "
            f"{payload.entry_interval}; older candles exist only for the time this app has been running and storing them (it stores them automatically for your pairs). "
            "A short window means few trades and a noisy result - try a longer timeframe (30m / 1h entries) for a longer test, or come back in a few weeks.")


def _engine(payload) -> dict:
    ep = settings_mod.engine_prefs()
    g = lambda k: getattr(payload, k, None)          # noqa: E731
    exit_mode = g("exit_mode") if g("exit_mode") in ("smart", "classic") else ep["exit_mode"]
    return {"amd_mode": payload.amd if payload.amd in ("off", "confirm", "require") else ep["amd"],
            "quality": payload.quality if payload.quality in ("standard", "selective") else ep["quality"],
            "daily_stop": payload.daily_stop if payload.daily_stop is not None else ep["daily_stop"],
            "smc": g("smc") if g("smc") in ("off", "confirm", "strict") else ep["smc"],
            "precision": g("precision") if g("precision") in ("off", "on", "strict") else ep["precision"],
            "rr_mode": g("rr_mode") if g("rr_mode") in ("auto", "fixed") else ep["rr_mode"],
            "rr_min": ep["rr_min"], "rr_max": g("rr_max") or ep["rr_max"],
            "entry_mode": g("entry_mode") if g("entry_mode") in ("market", "limit", "both") else "market",
            "reentry": ep["reentry"] if g("reentry") is None else bool(g("reentry")),
            "auto_regime": bool(ep.get("auto_regime", False)) if g("auto_regime") is None else bool(g("auto_regime")),
            "brain": bool(g("brain")), "brain_min_r": float(g("brain_min_r") or 0.0),
            "mgmt": trades_mod.mgmt_of({"mode": exit_mode, "early_exit": ep["early_exit"] if g("early_exit") is None else g("early_exit")})}


def _run(payload, df, df1, nwin, eng: dict, rr=None, be=None) -> dict:
    price = float(df["Close"].iloc[-1])
    spread = payload.spread if payload.spread is not None else round(price * 0.0001, 6)   # ~1 basis point of price
    runner = bt.run_backtest_split if eng.get("entry_mode") == "both" else bt.run_backtest
    return runner(df, payload.entry_interval, rr if rr is not None else payload.risk_reward, payload.min_agreement,
                           payload.sessions_only, payload.symbol, df1, be if be is not None else payload.breakeven_at_r,
                           style=payload.style, max_open=3 if payload.style == "swing" else 2, sens=payload.sens,
                           spread=spread, slippage=payload.slippage,
                           fill="next_open" if payload.realistic_fill else "close", news_windows=nwin, **eng)


def _run_body(payload, db: Session, user_id: int, progress=None) -> schemas.BacktestOut:
    period, df, df1 = _prepare(payload)
    nwin = news_mod.windows(db, payload.symbol, int(df.index[0].timestamp()), int(df.index[-1].timestamp()),
                            level=payload.news if payload.news in ("off", "high", "all") else None)
    eng = _engine(payload)
    result = _run(payload, df, df1, nwin, eng)

    stats = {k: result[k] for k in ("profit_factor", "max_drawdown_r", "best_streak", "worst_streak",
                                    "by_session", "by_direction", "equity_ts", "bars", "from_ts", "to_ts", "htf_source",
                                    "min_agreement_requested", "min_agreement_effective", "breakeven_at_r", "breakevens",
                                    "style", "max_open", "sens", "fill", "spread", "slippage", "skipped", "gate_blocks", "expired",
                                    "total_cost_r", "trades_per_day", "days", "diagnostics", "auto_regime", "regimes", "brain")}
    if payload.balance and payload.balance > 0:
        stats["money"] = bt.money_sim(result["trades"], float(payload.balance), float(payload.risk_pct), bool(payload.compound), avg_r=result.get("avg_r"),
                                      per_day=result.get("trades_per_day"), worst_streak=result.get("worst_streak"))
    stats["history_note"] = history_note(payload, float(result.get("days") or 0))
    stats["news_windows"] = len(nwin)
    stats["news_level"] = payload.news or settings_mod.news_prefs()["filter"]
    stats["engine"] = eng
    stats["params"] = payload.model_dump()
    rec = models.BacktestRun(
        user_id=user_id, symbol=payload.symbol, period=period,
        entry_interval=payload.entry_interval,
        total_trades=result["total_trades"], wins=result["wins"], losses=result["losses"],
        win_rate=result["win_rate"], net_r=result["net_r"], avg_r=result["avg_r"],
        equity_curve_json=json.dumps(result["equity_curve"]),
        trades_json=json.dumps(result["trades"]), stats_json=json.dumps(stats),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return _out(rec)




@router.post("/run", response_model=schemas.BacktestOut)
def run(
    payload: schemas.BacktestRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(auth.get_current_user),
):
    """Blocking version (kept for scripts). The page uses /run/start + /job/{id} so a long run never hits the request timeout."""
    return _run_body(payload, db, user.id)


COMPARE = [
    ("baseline", "Baseline (AMD off)", {"amd_mode": "off", "quality": "standard", "daily_stop": 0}),
    ("amd_confirm", "+ AMD confirms", {"amd_mode": "confirm", "quality": "standard", "daily_stop": 0}),
    ("amd_require", "AMD required", {"amd_mode": "require", "quality": "standard", "daily_stop": 0}),
    ("selective", "Selective quality", {"amd_mode": "off", "quality": "selective", "daily_stop": 0}),
    ("safe", "Selective + AMD + daily stop", {"amd_mode": "confirm", "quality": "selective", "daily_stop": 2}),
    ("strictest", "Strictest: AMD required + selective + daily stop", {"amd_mode": "require", "quality": "selective", "daily_stop": 2}),
    # Exit models: real runs showed most trades reach +1R but few reach 2R+, and the breakeven stop then hands the gain back.
    # v8 smart-money rules: same candles, only the SMC strictness changes
    ("smc_off", "SMC rules off (old engine)", {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "off"}),
    ("smc_confirm", "SMC confirm (breakers, inducement, quality scored)", {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm"}),
    ("smc_strict", "SMC strict (2+ quality factors, inducement, kill-zone scalps)", {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "strict"}),
    ("smc_best", "SMC strict + selective quality", {"amd_mode": "confirm", "quality": "selective", "daily_stop": 2, "smc": "strict"}),
    # v13: the new accuracy / exit / reward rules, one at a time and together, on the SAME candles
    ("v12", "Old rules: no precision filters, fixed reward, classic break-even, no re-entry",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "off", "rr_mode": "fixed", "exit": "classic", "reentry": False}),
    ("v13_filters", "+ precision filters only (opposing zone, structure, overlap-chop)",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "fixed", "exit": "classic", "reentry": False}),
    ("v13_exits", "+ precision + smart trailing stop",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "fixed", "exit": "smart", "reentry": False}),
    ("v13_auto", "+ precision + smart stop + dynamic R:R",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": False}),
    ("v13_full", "Everything: precision + smart stop + dynamic R:R + stop-hunt re-entry",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True}),
    ("v13_limit", "Everything + LIMIT entry at the retest price (MT5 limit orders: set in Bridge) - some signals never fill",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True, "entry_mode": "limit"}),
    ("v13_both", "Everything + HALF at the market now, HALF as a limit order (hybrid: the instant leg keeps the runaway trades)",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True, "entry_mode": "both"}),
    ("v13_early", "Everything + close early when a trade never works",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "auto", "exit": "smart", "early": True, "reentry": True}),
    ("v13_strict", "Everything + strict precision (displacement + FVG required)",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "strict", "rr_mode": "auto", "exit": "smart", "reentry": True}),
    ("v14_auto", "AUTO by market: trend / range / volatile each use their own settings",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True, "auto_regime": True}),
    ("v15_brain", "AUTO by market + the brain (learns as it goes, skips trades it expects to lose)",
     {"amd_mode": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm", "precision": "on", "rr_mode": "auto", "exit": "smart", "reentry": True, "auto_regime": True, "brain": True}),
    ("quick1", "Quick exit: 1R target, no breakeven", {"amd_mode": "off", "quality": "standard", "daily_stop": 2, "rr": 1.0, "be": 0}),
    ("quick15", "Quick exit: 1.5R target, no breakeven", {"amd_mode": "off", "quality": "standard", "daily_stop": 2, "rr": 1.5, "be": 0}),
    ("sel_quick1", "Selective + 1R target", {"amd_mode": "off", "quality": "selective", "daily_stop": 2, "rr": 1.0, "be": 0}),
    ("sel_quick15", "Selective + 1.5R target", {"amd_mode": "off", "quality": "selective", "daily_stop": 2, "rr": 1.5, "be": 0}),
]


QUICK_KEYS = ("v12", "v13_filters", "v13_exits", "v13_full", "v13_strict", "v13_both", "v14_auto", "v15_brain", "smc_confirm", "safe", "baseline")
_CTX: dict = {}               # filled before the worker processes are forked, so the candles are shared instead of copied


def _rows_for(payload) -> list:
    if getattr(payload, "compare_set", "quick") == "full":
        return list(COMPARE)
    return [c for k in QUICK_KEYS for c in COMPARE if c[0] == k]


def _compare_row(n: int) -> dict:
    """One row of the comparison (runs in a worker process or inline)."""
    c = _CTX
    key, label, eng_full = c["rows"][n]
    payload, df, df1, nwin, split = c["payload"], c["df"], c["df1"], c["nwin"], c["split"]
    eng = {**_engine(payload), **{k: v for k, v in eng_full.items() if k not in ("rr", "be", "exit", "early")}}
    if "exit" in eng_full:
        eng["mgmt"] = trades_mod.mgmt_of({"mode": eng_full["exit"], "early_exit": bool(eng_full.get("early"))})
    elif "rr" in eng_full or "be" in eng_full:
        eng["mgmt"] = {"mode": "classic"}                 # the quick-exit rows are defined with the classic break-even rule
    if "precision" not in eng_full:                       # the older rows keep the v12 entry rules so they stay comparable
        eng.update(precision="off", rr_mode="fixed", reentry=False)
    r = _run(payload, df, df1, nwin, eng, rr=eng_full.get("rr"), be=eng_full.get("be"))
    cl = [t for t in r["trades"] if t.get("result") in ("win", "loss", "breakeven")]
    oos = [t for t in cl if t["entry_ts"] >= split]
    d = r.get("diagnostics") or {}
    return {"key": key, "label": label, "engine": eng_full, "trades": r["total_trades"], "win_rate": r["win_rate"],
            "net_r": r["net_r"], "avg_r": r["avg_r"], "profit_factor": r["profit_factor"],
            "max_drawdown_r": r["max_drawdown_r"], "avg_win_r": d.get("avg_win_r"), "avg_loss_r": d.get("avg_loss_r"),
            "worst_streak": r["worst_streak"], "skipped": r["skipped"], "gate_blocks": r.get("gate_blocks"),
            "oos_trades": len(oos), "oos_net_r": round(sum(t["r"] for t in oos), 2),
            "oos_win_rate": round(100 * sum(1 for t in oos if t["result"] == "win") / len(oos), 1) if oos else None}


def _map_rows(n: int, progress=None, labels=None, fn=None) -> list[dict]:
    """Run the comparison rows in parallel worker processes (the engine is pure Python: threads would not help). Falls back to one at a time."""
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor, as_completed
    fn = fn or _compare_row
    workers = max(1, min(4, (os.cpu_count() or 2), n))
    if workers > 1 and "fork" in mp.get_all_start_methods():
        try:
            out: dict[int, dict] = {}
            with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("fork")) as ex:
                futs = {ex.submit(fn, i): i for i in range(n)}
                for k, f in enumerate(as_completed(futs)):
                    i = futs[f]
                    out[i] = f.result()
                    if progress:
                        progress(k + 1, n, f"{labels[i] if labels else i} (done)")
            return [out[i] for i in range(n)]
        except Exception:  # noqa: BLE001 - a broken pool must not lose the whole comparison
            log.exception("parallel compare failed, running one at a time")
    rows = []
    for i in range(n):
        if progress:
            progress(i, n, labels[i] if labels else str(i))
        rows.append(fn(i))
    return rows


def _compare_body(payload, db: Session, progress=None) -> dict:
    """Same candles, same costs, same news windows - only the engine strictness changes. Shows which setting loses least
    on YOUR data, with the last 30% of the period reported separately (out-of-sample) so a lucky fit does not fool you."""
    _, df, df1 = _prepare(payload)
    nwin = news_mod.windows(db, payload.symbol, int(df.index[0].timestamp()), int(df.index[-1].timestamp()),
                            level=payload.news if payload.news in ("off", "high", "all") else None)
    t0, t1 = int(df.index[0].timestamp()), int(df.index[-1].timestamp())
    split = t0 + int(0.7 * (t1 - t0))
    rows_def = _rows_for(payload)
    _CTX.clear()
    _CTX.update(rows=rows_def, payload=payload, df=df, df1=df1, nwin=nwin, split=split)
    rows = _map_rows(len(rows_def), progress, [r[1] for r in rows_def])
    _CTX.clear()
    ok = [r for r in rows if r["trades"] >= 15 and r["net_r"] > 0 and r["oos_net_r"] >= 0]
    best = max(ok, key=lambda r: r["net_r"] / (r["max_drawdown_r"] + 1.0)) if ok else None
    return {"symbol": payload.symbol, "entry_interval": payload.entry_interval, "style": payload.style, "days": round((t1 - t0) / 86400, 1),
            "history_note": history_note(payload, (t1 - t0) / 86400),
            "rows": rows, "recommended": best["key"] if best else None, "split_ts": split, "set": getattr(payload, "compare_set", "quick"),
            "verdict": ("Best risk-adjusted setting on this data: " + best["label"] + ". Check it also held up in the last 30% (out-of-sample) before trusting it."
                        if best else "No setting made money on this pair/timeframe in both the full period and the last 30% - do not trade it with these rules. Try another pair, timeframe or style.")}


@router.post("/compare")
def compare(
    payload: schemas.BacktestRequest,
    db: Session = Depends(get_db),
    user: models.User = Depends(auth.get_current_user),
):
    """Blocking version (kept for scripts). The page uses /compare/start + /job/{id}."""
    return _compare_body(payload, db)


# ---------------------------------------------------------------- background jobs
# A year of 5m candles takes ~1-2 minutes per run and "compare" runs 15 of them, far past the browser's 60 s request
# limit ("timeout of 60000ms exceeded"). The page now starts a job, polls it every 2 s and shows "run 4 of 15".
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="backtest")
log = logging.getLogger("goldsignal.backtest")


def _err_text(e: Exception) -> str:
    if isinstance(e, HTTPException):
        d = e.detail
        return d.get("message", str(d)) if isinstance(d, dict) else str(d)
    return f"{type(e).__name__}: {e}"


def _start(kind: str, payload, user_id: int) -> dict:
    with _JOBS_LOCK:
        now = time.time()
        for k in [k for k, j in _JOBS.items() if now - j["created"] > 3600]:
            _JOBS.pop(k, None)                                   # finished jobs are only kept for an hour
        if sum(1 for j in _JOBS.values() if j["user_id"] == user_id and j["status"] == "running") >= 2:
            raise HTTPException(429, "Two backtests are already running - wait for one to finish.")
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "kind": kind, "user_id": user_id, "status": "running", "created": now,
               "progress": {"done": 0, "total": 1 if kind == "run" else len(_rows_for(payload)), "label": "Loading candles"},
               "result": None, "error": None}
        _JOBS[jid] = job

    def progress(done, total, label):
        job["progress"] = {"done": done, "total": total, "label": label}

    def work():
        db = SessionLocal()
        try:
            job["result"] = (_run_body(payload, db, user_id).model_dump(mode="json") if kind == "run"
                             else _compare_body(payload, db, progress))
            job["status"] = "done"
        except Exception as e:  # noqa: BLE001 - the page shows the message instead of waiting forever
            log.exception("backtest job failed")
            job["error"], job["status"] = _err_text(e), "error"
        finally:
            db.close()
    _POOL.submit(work)
    return {"job_id": jid}


@router.post("/run/start")
def run_start(payload: schemas.BacktestRequest, user: models.User = Depends(auth.get_current_user)):
    return _start("run", payload, user.id)


@router.post("/compare/start")
def compare_start(payload: schemas.BacktestRequest, user: models.User = Depends(auth.get_current_user)):
    return _start("compare", payload, user.id)


@router.get("/job/{job_id}")
def job_status(job_id: str, user: models.User = Depends(auth.get_current_user)):
    j = _JOBS.get(job_id)
    if not j or j["user_id"] != user.id:
        raise HTTPException(404, "That backtest is no longer available (the server restarted or it is over an hour old) - run it again.")
    return {"status": j["status"], "progress": j["progress"], "error": j["error"],
            "result": j["result"] if j["status"] == "done" else None, "elapsed": round(time.time() - j["created"])}


@router.get("/history", response_model=List[schemas.BacktestOut])
def history(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    rows = db.query(models.BacktestRun).filter(
        models.BacktestRun.user_id == user.id
    ).order_by(desc(models.BacktestRun.created_at)).limit(30).all()
    return [_out(r) for r in rows]


from pydantic import BaseModel  # noqa: E402
from typing import Optional  # noqa: E402

eng_router = APIRouter(prefix="/engine", tags=["engine"])


class EngineSettings(BaseModel):
    amd: Optional[str] = None
    quality: Optional[str] = None
    daily_stop: Optional[int] = None
    smc: Optional[str] = None
    precision: Optional[str] = None      # off | on | strict
    rr_mode: Optional[str] = None        # auto | fixed
    rr_min: Optional[float] = None
    rr_max: Optional[float] = None
    exit_mode: Optional[str] = None      # smart | classic
    early_exit: Optional[bool] = None
    reentry: Optional[bool] = None
    auto_regime: Optional[bool] = None
    model_gate: Optional[bool] = None      # v15: live app signals must pass the brain


@eng_router.get("/settings")
def get_engine(user: models.User = Depends(auth.get_current_user)):
    return settings_mod.engine_prefs()


@eng_router.put("/settings")
def put_engine(p: EngineSettings, user: models.User = Depends(auth.get_current_user)):
    from ..routers import signals_router
    signals_router._REPLAY_CACHE.clear()
    return settings_mod.set_engine_prefs(p.amd, p.quality, p.daily_stop, p.smc, p.precision, p.rr_mode, p.rr_min, p.rr_max,
                                         p.exit_mode, p.early_exit, p.reentry, p.auto_regime, p.model_gate)


@router.get("/longterm")
def longterm_backtest(symbols: str = "", user: models.User = Depends(auth.get_current_user)):
    """v14: how the LONG-TERM calls (week and month ideas) would have worked on each pair's stored daily history (point-in-time, no look-ahead).
    The same rule that now creates long-term signals live."""
    from .. import position as pos
    from .. import bridge as bridge_mod
    from ..database import SessionLocal
    from ..data_fetcher import drop_incomplete, get_candles
    syms = [x.strip() for x in symbols.split(",") if x.strip()]
    if not syms:
        db = SessionLocal()
        try:
            syms = list(bridge_mod.my_pairs(db, user.id) or list(bridge_mod.KNOWN)[:8])
        finally:
            db.close()
    rows, errs = [], {}
    for sym in syms[:10]:
        try:
            dfd = drop_incomplete(get_candles(sym, "1d"), "1d")
            for hz in ("week", "month"):
                rows.append({"symbol": sym, **pos.track_record(dfd, hz)})
        except Exception as e:  # noqa: BLE001 - one pair must not hide the rest
            errs[sym] = str(e)[:160]
    done = [r for r in rows if r.get("closed")]
    tot = {"calls": sum(r["calls"] for r in rows), "closed": sum(r["closed"] for r in done), "net_r": round(sum(r["net_r"] for r in done), 2)}
    tot["avg_r"] = round(tot["net_r"] / tot["closed"], 2) if tot["closed"] else None
    return pos._plain({"rows": rows, "total": tot, "errors": errs,
                       "note": "Daily candles only, so these are few trades per pair by design; under ~30 closed calls in total is too few to trust."})


@eng_router.get("/regime")
def engine_regime(symbol: str, interval: str = "15m", user: models.User = Depends(auth.get_current_user)):
    """What kind of market is this pair in right now, and which settings 'Auto by market' uses for it."""
    from .. import regime as rg
    from ..data_fetcher import drop_incomplete, get_candles
    from ..structure import Bars
    try:
        de = drop_incomplete(get_candles(symbol, interval), interval)
    except DataUnavailable as e:
        raise HTTPException(503, str(e))
    info = rg.classify(Bars(de.tail(400)), min(len(de), 400) - 1)
    p = rg.preset(info["regime"])
    return {"symbol": symbol, "interval": interval, **info, "auto_on": bool(settings_mod.engine_prefs().get("auto_regime")),
            "uses": {k: p[k] for k in ("precision", "quality", "amd_mode", "smc", "rr_mode", "exit", "reentry")}, "why": p["why"]}

"""Database side of the brain's learning (see learn.py for the maths): gathers the training rows, caches one model per user / pair."""
from __future__ import annotations

import json
import logging
import time

from . import learn, models

log = logging.getLogger("goldsignal.learn")
CACHE: dict = {}              # (user_id, symbol) -> (built_at, model, rows)
TTL = 90                      # seconds: a new closed signal is picked up within a minute and a half
OTHER_PAIR_W = 0.4            # a signal on ANOTHER pair still teaches (sessions, patterns, zones behave alike) but counts less
MAX_ROWS = 4000


def rows_for(db, user_id: int, symbol: str) -> list[dict]:
    rows: list[dict] = []
    try:
        for rec in db.query(models.SignalRecord).filter(models.SignalRecord.user_id == user_id,
                                                        models.SignalRecord.status.in_(("won", "lost", "breakeven"))
                                                        ).order_by(models.SignalRecord.id.desc()).limit(MAX_ROWS).all():
            r = learn.row_from_record(rec, 1.0 if rec.symbol == symbol else OTHER_PAIR_W)
            if r:
                rows.append(r)
        for ls in db.query(models.BrainLesson).filter(models.BrainLesson.user_id == user_id).order_by(models.BrainLesson.id.desc()).limit(40).all():
            same = ls.symbol == symbol
            for r in json.loads(ls.rows_json or "[]"):
                rows.append({**r, "w": (0.5 if same else 0.2), "src": "history"})
    except Exception:  # noqa: BLE001 - the brain is advisory: no database trouble may take it down
        log.exception("learning rows failed")
    return rows[:MAX_ROWS * 2]


def get_model(db, user, symbol: str, force: bool = False) -> tuple[dict | None, list[dict]]:
    if user is None or db is None:
        return None, []
    key = (user.id, symbol)
    hit = CACHE.get(key)
    if hit and not force and time.time() - hit[0] < TTL:
        return hit[1], hit[2]
    rows = rows_for(db, user.id, symbol)
    model = learn.train(rows) if rows else None
    CACHE[key] = (time.time(), model, rows)
    if len(CACHE) > 200:
        CACHE.clear()
    return model, rows


def forget(user_id: int) -> None:
    for k in [k for k in CACHE if k[0] == user_id]:
        CACHE.pop(k, None)


def teach(db, user, symbol: str, interval: str = "15m", period: str = "60d") -> dict:
    """Run the current engine over the stored candles of the pair and keep the finished trades as training rows."""
    from . import backtest as bt
    from . import news as news_mod
    from . import settings as settings_mod
    from .data_fetcher import drop_incomplete, get_candles
    from .data_fetcher import INTERVAL_SECONDS
    df = drop_incomplete(get_candles(symbol, interval, period, live=False), interval)
    df1 = drop_incomplete(get_candles(symbol, "1h", live=False), "1h")
    if len(df) < 600:
        return {"ok": False, "message": f"Only {len(df)} stored candles - need at least 600 to teach from."}
    t0, t1 = int(df.index[0].timestamp()), int(df.index[-1].timestamp())
    nwin = news_mod.windows(db, symbol, t0, t1)
    step = INTERVAL_SECONDS[interval]
    spread = round(float(df["Close"].iloc[-1]) * 0.0001, 6)
    rows, net, n_tr = [], 0.0, 0
    for style in ("swing", "scalp"):
        res = bt.run_backtest(df, interval, 2.5, 60, True, symbol, df1, 1.0, style=style, max_open=3 if style == "swing" else 2,
                              spread=spread, fill="next_open", news_windows=nwin, **settings_mod.engine_kwargs())
        for t in res["trades"]:
            r = learn.row_from_bt(t, step)
            if r:
                rows.append({k: v for k, v in r.items() if k not in ("w", "src")})
                net += float(t.get("r", 0.0))
        n_tr += res["total_trades"]
    db.query(models.BrainLesson).filter(models.BrainLesson.user_id == user.id, models.BrainLesson.symbol == symbol).delete()
    db.add(models.BrainLesson(user_id=user.id, symbol=symbol, interval=interval, days=round((t1 - t0) / 86400, 1), n=len(rows),
                              net_r=round(net, 2), rows_json=json.dumps(rows[:1500])))
    db.commit()
    forget(user.id)
    return {"ok": True, "trades": len(rows), "days": round((t1 - t0) / 86400, 1), "net_r": round(net, 2), "interval": interval}


def side_features(direction: str, kill: str | None, pattern: str | None, zone: dict | None, with_trend: bool | None, vol_ratio) -> list[str]:
    """The clues the brain has about a setup that has not fired yet (fired signals carry more: grade, agreement, checks)."""
    return learn.feature_keys(direction=direction, session=kill, pattern=pattern, zone=zone, with_trend=with_trend, vol_ratio=vol_ratio)

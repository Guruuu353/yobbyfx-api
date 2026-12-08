"""Long-term signals (v14): a long-term idea that reaches status 'trade' (best grade, structure aligned, price inside its daily/weekly zone,
target >= 3R) becomes a tracked signal (style 'position'), the same as a 15m signal, and - only if the user allows it in the MT5 bridge -
an order. It is tracked on 1h candles and may run for weeks (week idea: 28 days, month idea: 84 days) instead of the 72 h of a short signal.

Nothing here is new analysis: position.analyse() decides, this only records, de-duplicates and hands over."""
from __future__ import annotations

import json
import logging
import time
from datetime import timezone

from . import models, position as pos
from .data_fetcher import DataUnavailable, drop_incomplete, get_candles

log = logging.getLogger("goldsignal.longsig")
EXPIRE_DAYS = {"week": 28, "month": 84}
DEDUPE_DAYS = {"week": 10, "month": 30}          # the same pair + direction + horizon is not signalled again within this long
MIN_RR_LIVE = 2.5                                # reward / risk from the CURRENT price (the plan's entry may be the zone edge)


def expire_hours(rec) -> float:
    try:
        h = (json.loads(rec.plan_json or "{}") or {}).get("horizon")
    except ValueError:
        h = None
    return 24.0 * EXPIRE_DAYS.get(h or "week", 28)


def _recent(db, user_id: int, symbol: str, direction: str, horizon: str):
    since = time.time() - DEDUPE_DAYS[horizon] * 86400
    for r in db.query(models.SignalRecord).filter(models.SignalRecord.user_id == user_id, models.SignalRecord.symbol == symbol,
                                                  models.SignalRecord.style == "position", models.SignalRecord.direction == direction).all():
        try:
            if (json.loads(r.plan_json or "{}") or {}).get("horizon") == horizon and r.created_at.replace(tzinfo=timezone.utc).timestamp() >= since:
                return r
        except ValueError:
            continue
    return None


def scan(db, user, symbols: list[str], hand_to_bridge: bool = True) -> list[dict]:
    """Record the long-term ideas that are ready now. Returns what happened per idea (for the UI / logs)."""
    from . import bridge
    out = []
    for sym in symbols:
        try:
            dfd = drop_incomplete(get_candles(sym, "1d"), "1d")
            a = pos.analyse(dfd, sym)
            if not a.get("ok"):
                continue
            h1 = drop_incomplete(get_candles(sym, "1h"), "1h")
            price = float(h1["Close"].iloc[-1])
        except DataUnavailable:
            continue
        except Exception:  # noqa: BLE001 - one broken pair must not stop the rest
            log.exception("long-term scan %s", sym)
            continue
        for hz, v in (a.get("views") or {}).items():
            if v.get("status") != "trade" or not v.get("best") or not v.get("plan"):
                continue
            p, d = v["plan"], 1 if v["direction"] == "BUY" else -1
            entry, sl, tp = price, float(p["stop"]), float(p["target"])
            risk, reward = (entry - sl) * d, (tp - entry) * d
            if risk <= 0 or reward <= 0 or reward / risk < MIN_RR_LIVE:
                out.append({"symbol": sym, "horizon": hz, "recorded": False, "why": "price already moved away from the plan - reward from here is under %.1fR" % MIN_RR_LIVE})
                continue
            if _recent(db, user.id, sym, v["direction"], hz):
                continue
            rr = round(reward / risk, 2)
            plan = {"horizon": hz, "label": v["label"], "zone": {**(p.get("zone") or {}), "formed_ts": None}, "target_why": p.get("target_why"), "reward_r": rr,
                    "style": "position", "bias_week": a.get("bias_week"), "bias_month": a.get("bias_month"),
                    "checks_ok": [c["label"] for c in v.get("checks", []) if c.get("ok")][:8]}
            rec = models.SignalRecord(
                user_id=user.id, symbol=sym, direction=v["direction"], bias_4h=("bullish" if d == 1 else "bearish"), entry_price=entry, stop_loss=sl, take_profit=tp,
                confidence=float(v["score"]) / 100.0, reason=f"Long-term {v['label']}: {p.get('target_why')}, grade {v['grade']}", status="open", entry_interval="1h",
                trigger_ts=int(h1.index[-1].timestamp()), agreement=float(v["score"]), grade=v["grade"], session_label="Long-term", risk_reward=rr,
                checks_json=json.dumps(v.get("checks", [])), style="position", trade_type=f"Long-term {v['direction']} ({v['label']})", current_sl=sl,
                be_moved=False, max_r=0.0, min_r=0.0, plan_json=json.dumps(plan, default=str), sens="normal",
                events_json=json.dumps([{"ts": int(h1.index[-1].timestamp()), "kind": "open", "text": f"Long-term {v['direction']} opened at {entry:.5g}"}]))
            db.add(rec)
            db.flush()
            db.add(models.Alert(user_id=user.id, kind="signal", symbol=sym, signal_id=rec.id, title=f"LONG-TERM {v['direction']} ({v['label']}) - {sym}",
                                message=f"grade {v['grade']} | entry {entry:.5g}  SL {sl:.5g}  TP {tp:.5g} ({rr}R) | trade runs for weeks - small size"))
            db.commit()
            out.append({"symbol": sym, "horizon": hz, "recorded": True, "id": rec.id, "direction": v["direction"], "rr": rr})
            if hand_to_bridge:
                try:
                    bridge.on_signal(db, user, rec, 0, None)
                except Exception:  # noqa: BLE001
                    log.exception("long-term bridge hand-off")
                    db.rollback()
    return out

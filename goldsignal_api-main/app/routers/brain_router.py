"""What the brain has learned from finished trades (see learn.py) and the 'Teach from history' job.

  GET  /brain/learning?symbol=      summary + walk-forward check of the odds
  POST /brain/teach                 {symbol, interval}  -> {job_id}      (runs the engine over the stored candles in the background)
  GET  /brain/teach/{job_id}        -> {status, result, error}
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import auth, learn, learn_db, models
from ..database import SessionLocal, get_db

log = logging.getLogger("goldsignal.brain")
router = APIRouter(prefix="/brain", tags=["brain"])
_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="teach")


@router.get("/learning")
def learning(symbol: str, db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    model, rows = learn_db.get_model(db, user, symbol, force=True)
    summ = learn.summarize_model(model)
    lesson = db.query(models.BrainLesson).filter(models.BrainLesson.user_id == user.id, models.BrainLesson.symbol == symbol
                                                 ).order_by(models.BrainLesson.id.desc()).first()
    live_rows = [r for r in rows if r.get("src") == "live" and (r.get("w") or 0) >= 1.0]
    return {"symbol": symbol, "summary": summ, "check": learn.calibration(live_rows or rows),
            "check_source": "your finished signals on this pair" if live_rows else "history lessons",
            "lesson": ({"at": lesson.created_at.isoformat() + "Z", "trades": lesson.n, "days": lesson.days, "net_r": lesson.net_r, "interval": lesson.interval}
                       if lesson else None)}


class TeachIn(BaseModel):
    symbol: str
    interval: str = "15m"


@router.post("/teach")
def teach(body: TeachIn, user: models.User = Depends(auth.get_current_user)):
    with _LOCK:
        now = time.time()
        for k in [k for k, j in _JOBS.items() if now - j["created"] > 3600]:
            _JOBS.pop(k, None)
        if any(j["user_id"] == user.id and j["status"] == "running" for j in _JOBS.values()):
            raise HTTPException(429, "The brain is already studying one pair - wait for it to finish.")
        jid = uuid.uuid4().hex[:12]
        job = {"id": jid, "user_id": user.id, "status": "running", "created": now, "result": None, "error": None}
        _JOBS[jid] = job

    def work():
        db = SessionLocal()
        try:
            u = db.query(models.User).filter(models.User.id == user.id).first()
            job["result"] = learn_db.teach(db, u, body.symbol, body.interval)
            job["status"] = "done"
        except Exception as e:  # noqa: BLE001 - shown on the page instead of waiting forever
            log.exception("teach failed")
            job["error"], job["status"] = f"{type(e).__name__}: {e}", "error"
        finally:
            db.close()
    _POOL.submit(work)
    return {"job_id": jid}


@router.get("/teach/{job_id}")
def teach_status(job_id: str, user: models.User = Depends(auth.get_current_user)):
    j = _JOBS.get(job_id)
    if not j or j["user_id"] != user.id:
        raise HTTPException(404, "That lesson is no longer available - start it again.")
    return {"status": j["status"], "result": j["result"], "error": j["error"], "elapsed": round(time.time() - j["created"])}

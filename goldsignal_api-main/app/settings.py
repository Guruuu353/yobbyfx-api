"""Persistent user-level data settings (single-user tool -> one JSON file next to the DB).

anchor  : how 4H / 1D / 1W candles are cut so they line up with your MetaTrader 5 chart
            "ny_close" -> MT5 servers on GMT+2 (winter) / GMT+3 (summer): day starts 17:00 New York
                          (this is what most brokers use)
            "utc"      -> servers on GMT+0 (day starts 00:00 UTC)
offsets : per-symbol price shift added to every candle so Yahoo prices match your broker's quote
            (e.g. futures-vs-spot difference). Set it from the app: Profile -> Match MetaTrader 5.
"""
from __future__ import annotations

import json
import os
import threading

_PATH = os.path.join(os.environ.get("GOLDSIGNAL_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."), "settings.json")
_lock = threading.Lock()
_state: dict | None = None
DEFAULTS = {"anchor": "ny_close", "server_offset": 3.0, "offsets": {}, "offset_set_at": {},
            "news": {"filter": "high", "before": 30, "after": 20},
            "engine": {"amd": "confirm", "quality": "standard", "daily_stop": 2, "smc": "confirm",
                       # v13: entry accuracy, dynamic reward, exits, second chance after a stop-hunt
                       "precision": "on", "rr_mode": "auto", "rr_min": 1.5, "rr_max": 5.0,
                       "exit_mode": "smart", "early_exit": False, "reentry": True, "auto_regime": False, "model_gate": False}}


def _load() -> dict:
    global _state
    if _state is None:
        try:
            with open(_PATH) as f:
                _state = {**DEFAULTS, **json.load(f)}
        except Exception:  # noqa: BLE001
            _state = json.loads(json.dumps(DEFAULTS))
    return _state


def get() -> dict:
    with _lock:
        return json.loads(json.dumps(_load()))


def _save() -> None:
    try:
        with open(_PATH, "w") as f:
            json.dump(_state, f, indent=2)
    except OSError:
        pass


def anchor() -> str:
    with _lock:
        return _load().get("anchor", "ny_close")


def set_anchor(value: str, offset: float | None = None) -> None:
    """ny_close = broker on GMT+2/+3 with US DST | utc = GMT+0 | fixed = a constant broker offset (e.g. GMT+3 all year)."""
    with _lock:
        st = _load()
        st["anchor"] = value if value in ("utc", "fixed") else "ny_close"
        if st["anchor"] == "fixed" and offset is not None:
            st["server_offset"] = max(-12.0, min(14.0, float(offset)))
        _save()


def server_offset() -> float:
    with _lock:
        return float(_load().get("server_offset", 3.0))


def offset(symbol: str) -> float:
    with _lock:
        return float(_load().get("offsets", {}).get(symbol, 0.0))


def set_offset(symbol: str, value: float | None, at: int | None = None) -> None:
    with _lock:
        st = _load()
        if not value:
            st["offsets"].pop(symbol, None)
            st["offset_set_at"].pop(symbol, None)
        else:
            st["offsets"][symbol] = float(value)
            st["offset_set_at"][symbol] = at
        _save()


def news_prefs() -> dict:
    with _lock:
        return {**DEFAULTS["news"], **(_load().get("news") or {})}


def set_news_prefs(filter: str | None = None, before: int | None = None, after: int | None = None) -> dict:
    with _lock:
        cur = {**DEFAULTS["news"], **(_load().get("news") or {})}
        if filter in ("off", "high", "all"):
            cur["filter"] = filter
        if before is not None:
            cur["before"] = max(0, min(240, int(before)))
        if after is not None:
            cur["after"] = max(0, min(240, int(after)))
        _load()["news"] = cur
        _save()
        return dict(cur)


def engine_prefs() -> dict:
    with _lock:
        return {**DEFAULTS["engine"], **(_load().get("engine") or {})}


def engine_kwargs() -> dict:
    """The engine switches as keyword arguments for run_backtest / Cfg (one place, so live, replay and backtest agree)."""
    from . import trades as _trades
    ep = engine_prefs()
    return {"amd_mode": ep["amd"], "quality": ep["quality"], "daily_stop": ep["daily_stop"], "smc": ep["smc"],
            "precision": ep["precision"], "rr_mode": ep["rr_mode"], "rr_min": ep["rr_min"], "rr_max": ep["rr_max"],
            "reentry": bool(ep["reentry"]), "auto_regime": bool(ep.get("auto_regime", False)), "mgmt": _trades.mgmt_of({"mode": ep["exit_mode"], "early_exit": ep["early_exit"]})}


def mgmt() -> dict:
    return engine_kwargs()["mgmt"]


def set_engine_prefs(amd: str | None = None, quality: str | None = None, daily_stop: int | None = None, smc: str | None = None,
                     precision: str | None = None, rr_mode: str | None = None, rr_min: float | None = None, rr_max: float | None = None,
                     exit_mode: str | None = None, early_exit: bool | None = None, reentry: bool | None = None,
                     auto_regime: bool | None = None, model_gate: bool | None = None) -> dict:
    with _lock:
        cur = {**DEFAULTS["engine"], **(_load().get("engine") or {})}
        if precision in ("off", "on", "strict"):
            cur["precision"] = precision
        if rr_mode in ("auto", "fixed"):
            cur["rr_mode"] = rr_mode
        if rr_min is not None:
            cur["rr_min"] = max(1.0, min(4.0, float(rr_min)))
        if rr_max is not None:
            cur["rr_max"] = max(1.5, min(10.0, float(rr_max)))
        if cur["rr_max"] < cur["rr_min"]:
            cur["rr_max"] = cur["rr_min"]
        if exit_mode in ("smart", "classic"):
            cur["exit_mode"] = exit_mode
        if early_exit is not None:
            cur["early_exit"] = bool(early_exit)
        if reentry is not None:
            cur["reentry"] = bool(reentry)
        if auto_regime is not None:
            cur["auto_regime"] = bool(auto_regime)
        if model_gate is not None:
            cur["model_gate"] = bool(model_gate)
        if smc in ("off", "confirm", "strict"):
            cur["smc"] = smc
        if amd in ("off", "confirm", "require"):
            cur["amd"] = amd
        if quality in ("standard", "selective"):
            cur["quality"] = quality
        if daily_stop is not None:
            cur["daily_stop"] = max(0, min(10, int(daily_stop)))
        _load()["engine"] = cur
        _save()
        return dict(cur)

"""
Currency exposure guard (pure, no database).

Pairs that share a currency tend to move together: BUY EURUSD and BUY GBPUSD are both "short USD", BUY EURUSD and SELL USDCHF are both
"short USD" too. Taking all of them is one idea taken three times, with three times the loss when the idea is wrong.
Every trade is split into its currency legs (BUY EURUSD = +EUR -USD); a new trade is refused when one of its currency legs is
already carried, in the same direction, by `max_same` open trades.
"""
from __future__ import annotations

METALS = ("XAU", "XAG")


def split_pair(name: str) -> tuple[str, str] | None:
    """'EURUSD' -> ('EUR','USD'); 'XAUUSD' -> ('XAU','USD'). Broker suffixes (m, .pro, #) are ignored. None if not a 6-letter pair."""
    letters = "".join(ch for ch in str(name).upper() if ch.isalpha())[:6]
    return (letters[:3], letters[3:6]) if len(letters) == 6 else None


def legs(name: str, direction: str) -> dict[str, int]:
    pr = split_pair(name)
    if not pr:
        return {}
    s = 1 if direction == "BUY" else -1
    return {pr[0]: s, pr[1]: -s}


def check(new_name: str, new_dir: str, active: list[tuple[str, str]], max_same: int) -> tuple[bool, str]:
    """active = [(pair name, direction)] of DISTINCT open trades. -> (ok, why-not). max_same <= 0 switches the guard off."""
    if max_same <= 0:
        return True, ""
    mine = legs(new_name, new_dir)
    for ccy, sign in mine.items():
        same = [f"{'BUY' if d == 'BUY' else 'SELL'} {n}" for n, d in active if legs(n, d).get(ccy) == sign]
        if len(same) >= max_same:
            word = "long" if sign > 0 else "short"
            return False, (f"Already {len(same)} open trades {word} {ccy} ({', '.join(same[:3])}) - another one is the same bet again "
                           f"(limit {max_same}, Expert options)")
    return True, ""


def summary(active: list[tuple[str, str]]) -> dict[str, int]:
    """Net exposure per currency: +2 = two trades long that currency."""
    out: dict[str, int] = {}
    for n, d in active:
        for ccy, s in legs(n, d).items():
            out[ccy] = out.get(ccy, 0) + s
    return {k: v for k, v in sorted(out.items()) if v}

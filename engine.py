"""FAM LINK — the decisions, pure (no network, no broker): what to do with one signed feed event.

The Link's OWN settings are the ceiling for everything (the friend's Railway variables — the FAMFOLIO server never sees
them and cannot raise them):
  FAMLINK_MODE            PAPER (default) or LIVE
  FAMLINK_MAX_CONTRACTS   per trade (default 1)
  FAMLINK_MAX_ORDER_USD   per trade (default 200)
  FAMLINK_DAILY_LOSS_USD  no new trades once today's realised + open loss reaches it (default 100)
  FAMLINK_MAX_OPEN        open positions at once (default 2)
  FAMLINK_STOP=1          no new trades at all (exits still run)
The server's sizePct (10–100) can only scale DOWN inside those.
"""
from __future__ import annotations

import base64
import json
import math
import os
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
STALE_OPEN_S = 90          # an OPEN older than this is history, not a signal (a restart must never replay entries)
ENTRY_SLIP = 0.05          # buy limit = the desk's fill + 5%, never more
EXIT_SLIP = 0.15           # sell limit = the desk's fill − 15% (a marketable exit), never under $0.05
FLATTEN_MIN = 15 * 60 + 50  # 0DTE positions close at 15:50 ET, feed or no feed


@dataclass(frozen=True)
class Cfg:
    mode: str = "PAPER"
    max_contracts: int = 1
    max_order_usd: float = 200.0
    daily_loss_usd: float = 100.0
    max_open: int = 2
    stopped: bool = False

    @staticmethod
    def from_env(env=os.environ) -> "Cfg":
        def num(k, d, cast=float):
            try:
                return cast(float(env.get(k) or d))
            except ValueError:
                return d
        return Cfg(mode="LIVE" if (env.get("FAMLINK_MODE") or "").upper() == "LIVE" else "PAPER",
                   max_contracts=max(1, num("FAMLINK_MAX_CONTRACTS", 1, int)), max_order_usd=max(1.0, num("FAMLINK_MAX_ORDER_USD", 200)),
                   daily_loss_usd=max(0.0, num("FAMLINK_DAILY_LOSS_USD", 100)), max_open=max(1, num("FAMLINK_MAX_OPEN", 2, int)),
                   stopped=(env.get("FAMLINK_STOP") or "") == "1")


def canonical(ev: dict) -> bytes:
    """Byte-for-byte the server's services/famfolio.canonical."""
    return json.dumps({k: v for k, v in ev.items() if k != "sig"}, sort_keys=True, separators=(",", ":")).encode()


def verify(ev: dict, pub_b64: str) -> bool:
    try:
        from nacl.signing import VerifyKey
        VerifyKey(base64.b64decode(pub_b64)).verify(canonical(ev), base64.b64decode(ev["sig"]))
        return True
    except Exception:  # noqa: BLE001
        return False


def tick(px: float, symbol: str) -> float:
    """Option price increments: SPX/indices $0.05 under $3 and $0.10 over; the ETFs and large caps FAM trades are in the
    penny program ($0.01 at every price)."""
    idx = symbol.upper() in ("SPX", "SPXW", "NDX", "RUT", "XSP")
    return (0.05 if px < 3 else 0.10) if idx else 0.01


def round_tick(px: float, symbol: str, up: bool) -> float:
    t = tick(px, symbol)
    n = px / t
    return round((math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)) * t, 2)


def et_min(ts_s: float) -> int:
    t = datetime.fromtimestamp(ts_s, ET)
    return t.hour * 60 + t.minute


def et_day(ts_s: float) -> str:
    return datetime.fromtimestamp(ts_s, ET).strftime("%Y-%m-%d")


def pos_key(ev: dict) -> str:
    return f"{ev.get('budget')}:{ev['symbol']}:{ev['expiry']}:{float(ev['strike']):g}{ev['right']}"


def day_loss(state: dict, day: str) -> float:
    """Today's realised loss (positive number) — open positions are protected by their stop at the broker."""
    pnl = sum(t.get("pnl") or 0 for t in state.get("closed") or [] if t.get("day") == day)
    return max(0.0, -pnl)


def plan_open(ev: dict, cfg: Cfg, state: dict, size_pct: float, now_s: float) -> tuple[dict | None, str]:
    """(order, why). order = {key, qty, limit, stop} or None with the reason it was skipped."""
    if cfg.stopped:
        return None, "FAMLINK_STOP is on"
    if now_s - ev["at"] / 1000 > STALE_OPEN_S:
        return None, f"signal is {int(now_s - ev['at'] / 1000)}s old — too late to follow"
    key = pos_key(ev)
    opens = state.get("positions") or {}
    if key in opens:
        return None, "already holding this contract for this budget"
    if len(opens) >= cfg.max_open:
        return None, f"max open {cfg.max_open} reached"
    day = et_day(now_s)
    lost = day_loss(state, day)
    if cfg.daily_loss_usd > 0 and lost >= cfg.daily_loss_usd:
        return None, f"daily loss limit ${cfg.daily_loss_usd:.0f} reached (${lost:.0f})"
    price = float(ev.get("price") or 0)
    if price <= 0:
        return None, "no price"
    limit = round_tick(price * (1 + ENTRY_SLIP), ev["symbol"], up=True)
    by_usd = int(cfg.max_order_usd // (limit * 100))
    qty = min(cfg.max_contracts, by_usd)
    qty = int(qty * max(0.1, min(1.0, size_pct / 100)))
    if qty < 1:
        return None, f"one contract at ${limit:.2f} is over the ${cfg.max_order_usd:.0f} cap"
    stop = ev.get("stop")
    stop = round_tick(float(stop), ev["symbol"], up=False) if stop and 0 < float(stop) < limit else None
    return {"key": key, "qty": qty, "limit": limit, "stop": stop}, "ok"


def plan_sell(ev: dict, state: dict) -> tuple[dict | None, str]:
    key = pos_key(ev)
    p = (state.get("positions") or {}).get(key)
    if not p or p.get("qty", 0) <= 0:
        return None, "not holding it"
    qty = p["qty"] if ev.get("closed") else max(1, min(p["qty"], int(round(p["qty"] * float(ev.get("frac") or 1)))))
    if not ev.get("closed") and p["qty"] > 1 and qty == p["qty"] and float(ev.get("frac") or 1) < 0.999:
        qty = p["qty"] - 1                       # a partial sell never closes all of a multi-contract position by rounding
    price = float(ev.get("price") or 0)
    limit = max(0.05, round_tick(price * (1 - EXIT_SLIP), ev["symbol"], up=False)) if price > 0 else 0.05
    return {"key": key, "qty": qty, "limit": limit}, "ok"


def flatten_due(p: dict, now_s: float) -> bool:
    """A position expiring today closes at 15:50 ET whatever the feed says (the feed may be down)."""
    return p.get("expiry") == et_day(now_s) and et_min(now_s) >= FLATTEN_MIN

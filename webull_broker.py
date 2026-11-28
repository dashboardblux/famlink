"""
(FAM LINK copy — this file is backend/services/webull_broker.py UNCHANGED; here it trades the FRIEND's own account with
 the FRIEND's own keys, set as variables on the friend's own Railway. Keep the two in sync.)

WEBULL BROKER — the DBX side of the Webull OpenAPI, for the desk's PERSONAL
account, through Webull's official SDK (`webull-openapi-python-sdk`).

2026-10-06, desk: "directly integrating the buy zones … have this system take
entries from buy zones … build this to connect to webull."

SAFETY IS IN THE CODE, not in a comment:
  • INERT until the desk sets WEBULL_APP_KEY / WEBULL_APP_SECRET on the server
    (Railway variables — never the frontend, never chat). Without them every
    call answers {"configured": False}.
  • SANDBOX BY DEFAULT. Only WEBULL_ENV=production reaches the real account.
  • ORDERS NEED A SECOND, SEPARATE SWITCH: AUTOTRADE_LIVE=1. Without it the
    write functions refuse; reads (accounts, positions, open orders, fills) work.
  • HARD CAPS ENFORCED HERE, whatever a client sends: options only, LIMIT only,
    BUY_TO_OPEN to enter and SELL_TO_CLOSE to exit (never a naked short),
    AUTOTRADE_MAX_ORDER_USD (default 500) and AUTOTRADE_MAX_CONTRACTS (default 10).
  • The SDK is imported lazily: a missing package is reported, never a crash.

Facts used (developer.webull.com, SDK 3.0.2): options take LIMIT / STOP_LOSS /
STOP_LOSS_LIMIT (no MARKET), time in force DAY or GTC, OTO/OCO/OTOCO are
equity-only; `position_intent` BUY_TO_OPEN / SELL_TO_CLOSE (2026-03-28); the
US trading host is api.webull.com. UNVERIFIED until the sandbox run: the
sandbox host name and the option `symbol` for SPX 0DTE (SPX vs SPXW) — both
are settings (WEBULL_API_HOST, the `symbol` field) for exactly that reason.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from pathlib import Path

log = logging.getLogger("webull_broker")

PROD_HOST = "api.webull.com"
SANDBOX_HOST = "api.sandbox.webull.com"


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _num(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


# Caps set from the dashboard (services/autotrade_settings); Railway's
# AUTOTRADE_MAX_* — when set — are ceilings above them.
_dash_caps: dict = {}


def set_dashboard_caps(c: dict) -> None:
    _dash_caps.clear()
    _dash_caps.update(c)


def effective_caps() -> dict:
    out = {}
    for k, env, dflt, cast in (("maxOrderUsd", "AUTOTRADE_MAX_ORDER_USD", 500.0, float),
                               ("maxContracts", "AUTOTRADE_MAX_CONTRACTS", 10, int)):
        vals = [v for v in (_dash_caps.get(k), _num(env, 0) if _env(env) else None) if v]
        out[k] = cast(min(vals)) if vals else dflt
    return out


def config() -> dict:
    """What the broker would do right now — no secrets in it."""
    key, secret = _env("WEBULL_APP_KEY"), _env("WEBULL_APP_SECRET")
    env = "production" if _env("WEBULL_ENV").lower() == "production" else "sandbox"
    host = _env("WEBULL_API_HOST") or (PROD_HOST if env == "production" else SANDBOX_HOST)
    try:
        import webull  # noqa: F401
        sdk = True
    except Exception:  # noqa: BLE001
        sdk = False
    return {
        "broker": "webull",
        "configured": bool(key and secret and sdk),
        "sdkInstalled": sdk,
        "keysSet": bool(key and secret),
        "env": env,
        "host": host,
        "accountIdSet": bool(_env("WEBULL_ACCOUNT_ID")),
        "liveEnabled": _env("AUTOTRADE_LIVE") == "1",
        "caps": effective_caps(),
        "ceilings": {"maxOrderUsd": _num("AUTOTRADE_MAX_ORDER_USD", 0) or None,
                     "maxContracts": int(_num("AUTOTRADE_MAX_CONTRACTS", 0)) or None},
    }


# ── PURE: the order and its caps (tested without the SDK) ────────────────────

def check_order(side: str, intent: str, qty: int, limit: float, caps: dict, order_type: str = "LIMIT") -> str | None:
    """Why this order may not be sent — or None. The server's rule, not the client's."""
    side, intent = (side or "").upper(), (intent or "").upper()
    if (side, intent) not in (("BUY", "BUY_TO_OPEN"), ("SELL", "SELL_TO_CLOSE")):
        return "only BUY_TO_OPEN entries and SELL_TO_CLOSE exits"
    if order_type not in ("LIMIT", "STOP_LOSS", "STOP_LOSS_LIMIT"):
        return "only LIMIT orders (and STOP_LOSS / STOP_LOSS_LIMIT protective stops)"
    if order_type != "LIMIT" and side != "SELL":
        return "a stop order may only close (SELL_TO_CLOSE)"
    if not isinstance(qty, int) or qty < 1:
        return "quantity must be a whole number of contracts ≥ 1"
    if qty > int(caps.get("maxContracts", 10)):
        return f"over the {caps.get('maxContracts')} contract cap"
    if not (limit and limit > 0):
        return "a positive LIMIT price is required (options take no market orders)"
    if side == "BUY" and qty * limit * 100 > float(caps.get("maxOrderUsd", 500)) + 1e-9:
        return f"order value ${qty * limit * 100:,.0f} over the ${caps.get('maxOrderUsd'):,.0f} cap"
    return None


def build_option_order(*, symbol: str, expiry: str, strike: float, right: str, side: str,
                       intent: str, qty: int, limit: float, client_order_id: str | None = None,
                       tif: str = "DAY", order_type: str = "LIMIT", stop: float | None = None) -> dict:
    """One single-leg option LIMIT (or STOP_LOSS_LIMIT) order in Webull's documented shape
    (developer.webull.com options page: `stop_price` + `limit_price` for STOP_LOSS_LIMIT)."""
    right = "CALL" if (right or "").upper() in ("C", "CALL") else "PUT"
    side = side.upper()
    # Webull lists SPX dailies (0DTE) as SPXW — read off the account's own
    # position on 2026-10-06 (SPXW 7810P exp 2026-10-06). The bot only trades dailies.
    symbol = "SPXW" if symbol.upper() in ("SPX", "SPXW") else symbol.upper()
    out = {
        "client_order_id": client_order_id or uuid.uuid4().hex[:24],
        "combo_type": "NORMAL",
        "order_type": order_type,
        "limit_price": f"{limit:.2f}",
        "quantity": str(int(qty)),
        "option_strategy": "SINGLE",
        "side": side,
        "position_intent": intent.upper(),
        "time_in_force": tif if tif in ("DAY", "GTC") else "DAY",
        "entrust_type": "QTY",
        "instrument_type": "OPTION",
        "market": "US",
        "symbol": symbol,
        "legs": [{
            "side": side,
            "quantity": str(int(qty)),
            "symbol": symbol,
            "strike_price": f"{float(strike):.2f}",
            "option_expire_date": expiry,          # YYYY-MM-DD
            "instrument_type": "OPTION",
            "option_type": right,
            "market": "US",
        }],
    }
    if order_type in ("STOP_LOSS", "STOP_LOSS_LIMIT"):
        out["stop_price"] = f"{float(stop):.2f}"
    if order_type == "STOP_LOSS":
        out.pop("limit_price", None)        # a stop-market carries only the trigger
    return out


def parse_detail(data) -> dict:
    """Webull's order-detail reply → {state, status, total, filled, price, limit, legIds}.

    Shape as Webull's own MCP server reads it (webull-openapi-mcp formatters.py
    _format_order_item / _extract_leg_ids): {client_order_id, combo_type,
    orders: [{status, total_quantity, filled_quantity, filled_price, limit_price,
    legs: [{id, quantity}]}]}; statuses (SDK OrderStatus): SUBMITTED,
    PARTIAL_FILLED, FILLED, CANCELLED, FAILED. Anything unreadable is WORKING
    with nothing filled — never an invented fill."""
    d = data
    if isinstance(d, dict) and isinstance(d.get("data"), (dict, list)):
        d = d["data"]
    if isinstance(d, list):
        d = d[0] if d and isinstance(d[0], dict) else {}
    orders = d.get("orders") if isinstance(d, dict) else None
    o = orders[0] if isinstance(orders, list) and orders and isinstance(orders[0], dict) else (d if isinstance(d, dict) else {})

    def num(v, cast=float):
        try:
            return cast(float(v)) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None
    status = str(o.get("status") or o.get("order_status") or "").upper().replace(" ", "_")
    filled = num(o.get("filled_quantity", o.get("filled_qty")), int) or 0
    state = ("FILLED" if status == "FILLED" else "DEAD" if status in ("CANCELLED", "CANCELED", "FAILED", "REJECTED", "EXPIRED")
             else "WORKING")
    legs = [str(g.get("id")) for g in (o.get("legs") or []) if isinstance(g, dict) and g.get("id")]
    return {"state": state, "status": status, "total": num(o.get("total_quantity"), int), "filled": filled,
            "price": num(o.get("filled_price", o.get("avg_filled_price"))), "limit": num(o.get("limit_price")),
            "legIds": legs}


# ── THE SDK (lazy) ───────────────────────────────────────────────────────────

_cache: dict = {}

# ── THE API TOKEN (2026-10-07) ───────────────────────────────────────────────
# Webull's OpenAPI issues an access TOKEN the account holder approves in the
# Webull app (2FA); the SDK keeps it in a local token.txt and re-uses it (15
# days). Railway gives every deploy a fresh container, so the approved token was
# thrown away on each deploy and EVERY read started its own approval request —
# measured 2026-10-07 01:48: a pile of "status not verified … waiting (5s/300s)"
# inits after one deploy, the account read failing 417 meanwhile. Now:
#   • ONE approval request at a time, in the background — no request blocks on it;
#   • the approved token is kept in Redis and restored before the next
#     container's first call, so a redeploy re-uses it instead of asking again;
#   • the state is reported (/autotrade/status → webullAuth) so the desk knows
#     when Webull is waiting for an approval in the app.
TOKEN_DIR = os.getenv("WEBULL_OPENAPI_TOKEN_DIR") or "/tmp/webull-openapi-token"
TOKEN_KEY = "webull:openapi:token"
TOKEN_WAIT_S = 300           # how long one request waits for the approval in the app
AUTH_RETRY_S = 120           # after a request expires, the next read starts a new one no sooner
AUTH_JOIN_S = 8.0            # a read waits this long for a restored token to come back, then answers "pending"
_auth: dict = {"state": "IDLE", "since": 0.0, "error": None, "thread": None}
_auth_lock = threading.Lock()


class WebullPending(RuntimeError):
    """The client is not ready: Webull is waiting for the API login to be approved in the app."""


def auth_status() -> dict:
    a = {k: v for k, v in _auth.items() if k != "thread"}
    if _cache.get("tc") is not None:
        a["state"] = "READY"
    return a


def _sync_redis():
    try:
        import redis as _redis_mod
        url = os.getenv("REDIS_URL")
        return _redis_mod.Redis.from_url(url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2) if url else None
    except Exception:  # noqa: BLE001
        return None


def _token_path() -> Path:
    return Path(TOKEN_DIR) / "token.txt"


def _restore_token() -> bool:
    """Put the last APPROVED token back where the SDK looks for it (a fresh container)."""
    p = _token_path()
    if p.exists():
        return True
    r = _sync_redis()
    try:
        v = r.get(TOKEN_KEY) if r else None
    except Exception:  # noqa: BLE001
        v = None
    if not v:
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(v, encoding="utf-8")
        return True
    except Exception:  # noqa: BLE001
        return False


def _persist_token() -> None:
    """Keep the SDK's token.txt in Redis once it is APPROVED (third line NORMAL)."""
    try:
        v = _token_path().read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return
    lines = v.splitlines()
    if len(lines) >= 3 and lines[2].strip() == "NORMAL":
        r = _sync_redis()
        try:
            if r:
                r.set(TOKEN_KEY, v, ex=16 * 86400)
        except Exception:  # noqa: BLE001
            pass


def _auth_worker(key) -> None:
    try:
        tc = _new_client()
        _cache.update(key=key, tc=tc, aid=None)
        _auth.update(state="READY", since=time.time(), error=None)
        log.warning("webull_auth_ready")
    except Exception as e:  # noqa: BLE001
        _auth.update(state="FAILED", since=time.time(), error=str(e)[:300])
        log.warning("webull_auth_failed %s", e)


def start_auth(force: bool = False) -> dict:
    """Start (at most) ONE background approval request; returns the state."""
    key = (_env("WEBULL_APP_KEY"), _env("WEBULL_ENV"), _env("WEBULL_API_HOST"))
    with _auth_lock:
        t = _auth.get("thread")
        if t is not None and t.is_alive():
            return auth_status()
        if not force and _auth["state"] == "FAILED" and time.time() - _auth["since"] < AUTH_RETRY_S:
            return auth_status()
        t = threading.Thread(target=_auth_worker, args=(key,), name="webull-auth", daemon=True)
        _auth.update(state="PENDING", since=time.time(), error=None, thread=t)
        t.start()
    return auth_status()


def _client():
    key = (_env("WEBULL_APP_KEY"), _env("WEBULL_ENV"), _env("WEBULL_API_HOST"))
    if _cache.get("key") == key and _cache.get("tc") is not None:
        return _cache["tc"]
    if _cache.get("key") not in (None, key):
        _cache.update(key=None, tc=None, aid=None)
    start_auth()
    t = _auth.get("thread")
    if t is not None and t.is_alive():
        t.join(timeout=AUTH_JOIN_S)    # a restored, still-valid token comes back in a moment
    if _cache.get("tc") is not None:
        return _cache["tc"]
    a = auth_status()
    if a["state"] == "FAILED":
        raise WebullPending(f"Webull API login not approved — {a.get('error') or 'expired'}; open the Webull app to approve, or press RESEND")
    raise WebullPending("Webull is waiting for you to approve the API login in the Webull app")


def _new_client():
    cfg = config()
    if not cfg["configured"]:
        raise RuntimeError("webull not configured" if cfg["sdkInstalled"] else "webull SDK not installed")
    from webull.core.client import ApiClient            # type: ignore
    from webull.trade.trade_client import TradeClient   # type: ignore
    api = ApiClient(_env("WEBULL_APP_KEY"), _env("WEBULL_APP_SECRET"), "us",
                    token_check_duration_seconds=TOKEN_WAIT_S, token_check_interval_seconds=5)
    api.add_endpoint("us", cfg["host"])
    api.set_token_dir(TOKEN_DIR)
    _restore_token()
    tc = TradeClient(api)               # token init: re-uses the restored token, or waits for the approval
    _persist_token()
    return tc


def _json(res) -> object:
    try:
        return res.json()
    except Exception:  # noqa: BLE001
        return {"status": getattr(res, "status_code", None)}


def account_id(tc=None) -> str:
    aid = _env("WEBULL_ACCOUNT_ID")
    if aid:
        return aid
    if _cache.get("aid"):
        return _cache["aid"]
    tc = tc or _client()
    data = _json(tc.account_v2.get_account_list())
    rows = data if isinstance(data, list) else (data or {}).get("data") or []
    if not rows:
        raise RuntimeError("no Webull account returned")
    _cache["aid"] = str(rows[0].get("account_id") or rows[0].get("accountId"))
    return _cache["aid"]


def read_account() -> dict:
    """Read-only: balance, positions, open orders. Works without the live switch."""
    tc = _client()
    aid = account_id(tc)
    return {
        "balance": _json(tc.account_v2.get_account_balance(aid)),
        "positions": _json(tc.account_v2.get_account_position(aid)),
        "openOrders": _json(tc.order_v3.get_order_open(aid)),
    }


def _err(e: Exception) -> dict:
    """An SDK exception as a refusal the caller can show (never a crash)."""
    msg = getattr(e, "error_msg", None) or str(e)
    code = getattr(e, "error_code", None)
    return {"ok": False, "error": f"webull: {code + ': ' if code else ''}{msg}"[:300]}


def place_option_limit(*, symbol: str, expiry: str, strike: float, right: str, side: str,
                       intent: str, qty: int, limit: float, client_order_id: str | None = None,
                       order_type: str = "LIMIT", stop: float | None = None) -> dict:
    """Send ONE single-leg option LIMIT (or STOP_LOSS_LIMIT) order — only with AUTOTRADE_LIVE=1 and inside the caps."""
    cfg = config()
    if not cfg["liveEnabled"]:
        return {"ok": False, "refused": "the live switch (AUTOTRADE_LIVE=1) is off"}
    no = check_order(side, intent, qty, limit, cfg["caps"], order_type)
    if no:
        return {"ok": False, "refused": no}
    try:
        tc = _client()
        order = build_option_order(symbol=symbol, expiry=expiry, strike=strike, right=right, side=side,
                                   intent=intent, qty=qty, limit=limit, client_order_id=client_order_id,
                                   order_type=order_type, stop=stop)
        res = tc.order_v3.place_order(account_id(tc), [order])
    except Exception as e:  # noqa: BLE001
        return _err(e)
    out = {"ok": getattr(res, "status_code", 0) == 200, "status": getattr(res, "status_code", None),
           "clientOrderId": order["client_order_id"], "response": _json(res), "env": cfg["env"]}
    log.warning("webull_order_sent env=%s %s %s %sx %s %s @ %.2f -> %s",
                cfg["env"], intent, symbol, qty, strike, right, limit, out["status"])
    return out


def cancel(client_order_id: str) -> dict:
    cfg = config()
    if not cfg["liveEnabled"]:
        return {"ok": False, "refused": "the live switch (AUTOTRADE_LIVE=1) is off"}
    try:
        tc = _client()
        res = tc.order_v3.cancel_order(account_id(tc), client_order_id)
    except Exception as e:  # noqa: BLE001
        return _err(e)
    return {"ok": getattr(res, "status_code", 0) == 200, "response": _json(res)}


def order_detail(client_order_id: str) -> dict:
    """The order's state at Webull, parsed (parse_detail). Reads work without the live switch."""
    try:
        tc = _client()
        return parse_detail(_json(tc.order_v3.get_order_detail(account_id(tc), client_order_id)))
    except Exception as e:  # noqa: BLE001
        return {"state": "WORKING", "status": "", "filled": 0, "price": None, "total": None, "limit": None,
                "legIds": [], "error": _err(e)["error"]}


def replace_limit(client_order_id: str, limit: float, qty: int | None = None) -> dict:
    """Re-price a working option order IN PLACE — no cancel/resend gap, so no
    double fill. Shape as Webull's own MCP server sends it for US options:
    {client_order_id, limit_price, [quantity], legs: [{id, [quantity]}]} with the
    leg ids read from the order detail."""
    cfg = config()
    if not cfg["liveEnabled"]:
        return {"ok": False, "refused": "the live switch (AUTOTRADE_LIVE=1) is off"}
    try:
        tc = _client()
        aid = account_id(tc)
        det = parse_detail(_json(tc.order_v3.get_order_detail(aid, client_order_id)))
        mod: dict = {"client_order_id": client_order_id, "limit_price": f"{float(limit):.2f}"}
        if qty is not None:
            mod["quantity"] = str(int(qty))
        if det["legIds"]:
            mod["legs"] = [{"id": i, **({"quantity": str(int(qty))} if qty is not None else {})} for i in det["legIds"]]
        res = tc.order_v3.replace_order(aid, [mod])
    except Exception as e:  # noqa: BLE001
        return _err(e)
    return {"ok": getattr(res, "status_code", 0) == 200, "response": _json(res)}

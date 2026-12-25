"""FAM LINK — runs on a FRIEND's own Railway, with the FRIEND's own Webull keys. Follows the desk's signed FAMFOLIO feed.

Variables (Railway → this service → Variables):
  FAMLINK_SERVER     the FAMFOLIO server address (FAMFOLIO app → Your Link)
  FAMLINK_TOKEN      the Link token (FAMFOLIO app → Settings → Link token; shown once)
  FAMLINK_PUBKEY     the feed's public key (FAMFOLIO app → Settings) — every event is checked against it
  FAMLINK_PANEL_KEY  a password of your choosing for the STOP button on this Link's page
  FAMLINK_MODE · FAMLINK_MAX_CONTRACTS · FAMLINK_MAX_ORDER_USD · FAMLINK_DAILY_LOSS_USD · FAMLINK_MAX_OPEN · FAMLINK_STOP  (engine.py)
  LIVE only:  WEBULL_APP_KEY · WEBULL_APP_SECRET · WEBULL_ENV=production   (approve the API login in the Webull app)
  FAMLINK_DATA       where the Link keeps its state (default /data — attach a Railway volume there)
  FAMLINK_APP        the FAMFOLIO app address for the one-tap Connect button (default https://dbx-zeta.vercel.app)

ONE-TAP CONNECT (2026-12-24): FAMLINK_TOKEN is optional. A Link with no token shows "Connect to my FAMFOLIO"; the friend
taps it, their own FAMFOLIO phone makes the token and the server hands it to POST /pair here (checked against this
Link's one-time pair secret, kept in /data/pair.json). Nothing to copy or paste.

GO LIVE FORM (2026-12-24): the friend's own Link page takes their Webull App Key + App Secret (with their STOP PIN), keeps them
ONLY on this Link's /data volume (live.json, owner-only), asks Webull for the API approval, and switches LIVE / back to PAPER
on the PIN. Nothing touches Railway's settings; the keys never leave the friend's Link. A switch only happens with nothing open.

EXITS DO NOT NEED THE FEED: a LIVE entry places a protective STOP at Webull right after it fills, and anything expiring
today is closed at 15:50 ET by the Link itself.
"""
from __future__ import annotations

import asyncio
import dataclasses
import hmac
import html
import json
import logging
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

import engine as E

log = logging.getLogger("famlink")
logging.basicConfig(level=logging.INFO)
POLL_S = 2.0
SIGNED_OUT_WAIT_S = 60.0
FILL_WAIT_S = 60


def _data() -> Path:
    p = Path(os.getenv("FAMLINK_DATA") or "/data")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        p = Path("/tmp/famlink")
        p.mkdir(parents=True, exist_ok=True)
    return p


class Pairing:
    """The one-tap Connect record: the pair secret this Link shows on its page, and what FAMFOLIO sent back."""
    def __init__(self, path: Path | None = None):
        self.path = (path or _data()) / "pair.json"
        try:
            self.p = json.loads(self.path.read_text())
        except Exception:  # noqa: BLE001
            self.p = {}
        if not self.p.get("secret"):
            self.p["secret"] = secrets.token_urlsafe(24)
            self.save()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.p))
        tmp.replace(self.path)


class LiveStore:
    """The friend's Webull keys + the mode they picked on this page. Owner-only file on the /data volume."""
    def __init__(self, path: Path | None = None):
        self.path = (path or _data()) / "live.json"
        try:
            self.v = json.loads(self.path.read_text())
        except Exception:  # noqa: BLE001
            self.v = {}

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.v))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    @property
    def has_keys(self) -> bool:
        return bool(self.v.get("key") and self.v.get("secret"))

    def apply_env(self) -> None:
        """Put the saved keys where the Webull connector reads them (Railway variables still win if set)."""
        if self.has_keys and not os.getenv("WEBULL_APP_KEY"):
            os.environ["WEBULL_APP_KEY"], os.environ["WEBULL_APP_SECRET"] = self.v["key"], self.v["secret"]
            os.environ["WEBULL_ENV"] = "production"


def _wb():
    os.environ.setdefault("WEBULL_OPENAPI_TOKEN_DIR", str(_data() / "webull-token"))
    import webull_broker as wb
    return wb


class State:
    def __init__(self, path: Path | None = None):
        self.path = (path or _data()) / "state.json"
        try:
            self.s = json.loads(self.path.read_text())
        except Exception:  # noqa: BLE001
            self.s = {}
        self.s.setdefault("since", 0)
        self.s.setdefault("positions", {})
        self.s.setdefault("closed", [])
        self.s.setdefault("log", [])
        self.s.setdefault("halted", False)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s))
        tmp.replace(self.path)

    def note(self, text: str) -> None:
        log.info(text)
        self.s["log"] = [{"at": time.time(), "text": text}, *self.s["log"]][:200]


# ── brokers ─────────────────────────────────────────────────────────────────────────────────────────────────────────
class PaperBroker:
    """Fills at the desk's own fill price (the price the event carries): what following would have done, no money."""
    name = "PAPER"

    async def buy(self, ev: dict, order: dict) -> dict:
        return {"filled": order["qty"], "price": float(ev["price"]), "stopId": None}

    async def sell(self, p: dict, qty: int, limit: float, price_hint: float | None) -> dict:
        return {"filled": qty, "price": float(price_hint if price_hint is not None else limit)}

    async def replace_stop(self, p: dict) -> None:
        return None


class WebullBroker:
    """The friend's own Webull account through backend/services/webull_broker (its caps are set from this Link's)."""
    name = "LIVE"

    def __init__(self, cfg: E.Cfg):
        os.environ["AUTOTRADE_LIVE"] = "1"
        os.environ["AUTOTRADE_MAX_CONTRACTS"] = str(cfg.max_contracts)
        os.environ["AUTOTRADE_MAX_ORDER_USD"] = str(cfg.max_order_usd)
        # The Webull API approval must outlive a restart. A Link has no Redis, so the broker's default (/tmp) would be wiped on
        # every redeploy → a new "approve" request in the Webull app each time, and no trading until it is approved.
        # Keep it on the /data volume instead. Set BEFORE the import: the broker reads it once, at import.
        os.environ.setdefault("WEBULL_OPENAPI_TOKEN_DIR", str(_data() / "webull-token"))
        import webull_broker as wb
        self.wb = wb

    async def _wait(self, coid: str) -> dict:
        t0 = time.time()
        det = {"state": "WORKING", "filled": 0}
        while time.time() - t0 < FILL_WAIT_S:
            det = await asyncio.to_thread(self.wb.order_detail, coid)
            if det["state"] in ("FILLED", "DEAD"):
                return det
            await asyncio.sleep(2)
        await asyncio.to_thread(self.wb.cancel, coid)
        await asyncio.sleep(2)
        return await asyncio.to_thread(self.wb.order_detail, coid)

    def _contract(self, p: dict) -> dict:
        return {"symbol": p["symbol"], "expiry": p["expiry"], "strike": float(p["strike"]), "right": p["right"]}

    async def _stop(self, p: dict) -> str | None:
        if not p.get("stop") or p["qty"] < 1:
            return None
        r = await asyncio.to_thread(lambda: self.wb.place_option_limit(**self._contract(p), side="SELL", intent="SELL_TO_CLOSE", qty=p["qty"],
                                                                         limit=p["stop"], order_type="STOP_LOSS", stop=p["stop"]))
        return r.get("clientOrderId") if r.get("ok") else None

    async def buy(self, ev: dict, order: dict) -> dict:
        coid = uuid.uuid4().hex[:24]
        c = {"symbol": ev["symbol"], "expiry": ev["expiry"], "strike": float(ev["strike"]), "right": ev["right"]}
        r = await asyncio.to_thread(lambda: self.wb.place_option_limit(**c, side="BUY", intent="BUY_TO_OPEN", qty=order["qty"],
                                                                         limit=order["limit"], client_order_id=coid))
        if not r.get("ok"):
            return {"filled": 0, "error": r.get("refused") or r.get("error") or f"status {r.get('status')}"}
        det = await self._wait(coid)
        filled = int(det.get("filled") or 0)
        out = {"filled": filled, "price": det.get("price") or order["limit"], "stopId": None}
        if filled:
            out["stopId"] = await self._stop({**c, "qty": filled, "stop": order.get("stop")})
        return out

    async def sell(self, p: dict, qty: int, limit: float, price_hint: float | None) -> dict:
        if p.get("stopId"):                                   # the stop must not sell the same contracts twice
            await asyncio.to_thread(self.wb.cancel, p["stopId"])
            p["stopId"] = None
        coid = uuid.uuid4().hex[:24]
        r = await asyncio.to_thread(lambda: self.wb.place_option_limit(**self._contract(p), side="SELL", intent="SELL_TO_CLOSE", qty=qty,
                                                                         limit=limit, client_order_id=coid))
        if not r.get("ok"):
            return {"filled": 0, "error": r.get("refused") or r.get("error")}
        det = await self._wait(coid)
        return {"filled": int(det.get("filled") or 0), "price": det.get("price") or limit}

    async def replace_stop(self, p: dict) -> None:
        if p.get("stopId"):
            await asyncio.to_thread(self.wb.cancel, p["stopId"])
        p["stopId"] = await self._stop(p)


# ── the loop ────────────────────────────────────────────────────────────────────────────────────────────────────────
class Link:
    def __init__(self, cfg: E.Cfg | None = None, state: State | None = None, broker=None, http=None):
        self.cfg = cfg or E.Cfg.from_env()
        self.st = state or State()
        self.live = LiveStore(self.st.path.parent)
        self.live.apply_env()
        if self.live.v.get("mode") in ("LIVE", "PAPER") and cfg is None:
            self.cfg = dataclasses.replace(self.cfg, mode=self.live.v["mode"])   # the friend's own switch on this page wins
        self.broker = broker or (WebullBroker(self.cfg) if self.cfg.mode == "LIVE" else PaperBroker())
        self.http = http
        self.pairing = Pairing(self.st.path.parent)
        pp = self.pairing.p
        self.server = (os.getenv("FAMLINK_SERVER") or pp.get("server") or "").rstrip("/")
        self.token = os.getenv("FAMLINK_TOKEN") or pp.get("token") or ""
        self.pub = os.getenv("FAMLINK_PUBKEY") or pp.get("pubkey") or ""
        self.friend = pp.get("name") or ""
        self.signed_out_until = 0.0
        self.last_ok = 0.0
        self.last_error: str | None = None
        self.size_pct = 100.0
        self.server_status = "?"

    def hello(self) -> dict:
        """The token, plus what the friend's FAMFOLIO phone shows: this Link's mode and its own page (Railway sets
        RAILWAY_PUBLIC_DOMAIN), so the phone can say PAPER / LIVE and offer an "Open my Link" button. Nothing else."""
        h = {"X-Link-Token": self.token, "X-Link-Mode": self.cfg.mode}
        dom = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
        if dom:
            h["X-Link-Url"] = f"https://{dom}"
        return h

    async def fetch(self) -> list[dict]:
        r = await self.http.get(f"{self.server}/api/v1/famfolio/feed", params={"since": self.st.s["since"]},
                                headers=self.hello(), timeout=8)
        if r.status_code in (401, 403):
            # a revoked / expired link token is not retried every 2 s (12-20: one link asked 430× in 15 min) —
            # SIGNED_OUT_WAIT_S between tries; the stops at Webull and the 15:50 flatten keep running meanwhile
            self.signed_out_until = time.time() + SIGNED_OUT_WAIT_S
            raise RuntimeError(f"feed {r.status_code}: this Link is signed out — open this page and tap Connect to my FAMFOLIO")
        if r.status_code != 200:
            raise RuntimeError(f"feed {r.status_code}: {r.text[:120]}")
        j = r.json()
        self.size_pct = float(j.get("sizePct") or 100)
        self.server_status = j.get("status") or "?"
        return j.get("events") or []

    async def handle(self, ev: dict, now_s: float) -> None:
        if not E.verify(ev, self.pub):
            self.st.note(f"✗ dropped event {ev.get('seq')}: the signature does not match the pinned key")
            return
        if ev["kind"] in ("OPEN", "ADD"):
            if ev["kind"] == "ADD":
                self.st.note(f"· {ev['setup']} added on {ev['symbol']} {ev['strike']:g}{ev['right']} — the Link does not add")
                return
            if self.st.s.get("halted"):
                self.st.note("· skipped an entry: STOP pressed on this Link")
                return
            order, why = E.plan_open(ev, self.cfg, self.st.s, self.size_pct, now_s)
            tag = f"{ev['symbol']} {float(ev['strike']):g}{ev['right']} ({ev.get('setup')})"
            if not order:
                self.st.note(f"· skipped {tag}: {why}")
                return
            res = await self.broker.buy(ev, order)
            if not res.get("filled"):
                self.st.note(f"✗ {tag}: not filled at ≤ {order['limit']:.2f}{' — ' + res['error'] if res.get('error') else ''}")
                return
            self.st.s["positions"][order["key"]] = {"key": order["key"], "budget": ev.get("budget"), "setup": ev.get("setup"),
                                                    "symbol": ev["symbol"], "expiry": ev["expiry"], "strike": ev["strike"], "right": ev["right"],
                                                    "qty": res["filled"], "entry": res["price"], "stop": order.get("stop"),
                                                    "stopId": res.get("stopId"), "openedAt": now_s, "cost": res["price"] * 100 * res["filled"]}
            self.st.note(f"✓ {self.broker.name} bought {res['filled']}× {tag} @ {res['price']:.2f}"
                         f"{' · stop ' + format(order['stop'], '.2f') + ' at Webull' if res.get('stopId') else ''}")
        elif ev["kind"] == "SELL":
            plan, why = E.plan_sell(ev, self.st.s)
            if plan:
                await self._sell(self.st.s["positions"][plan["key"]], plan["qty"], plan["limit"], ev.get("price"), "the desk sold", now_s)

    async def _sell(self, p: dict, qty: int, limit: float, hint, why: str, now_s: float) -> None:
        res = await self.broker.sell(p, qty, limit, hint)
        n = int(res.get("filled") or 0)
        tag = f"{p['symbol']} {float(p['strike']):g}{p['right']}"
        if not n:
            self.st.note(f"✗ sell {qty}× {tag} not filled ({why}){' — ' + res['error'] if res.get('error') else ''}")
            await self.broker.replace_stop(p)
            return
        pnl = (res["price"] - p["entry"]) * 100 * n
        p["qty"] -= n
        self.st.s["closed"].append({"day": E.et_day(now_s), "key": p["key"], "qty": n, "entry": p["entry"], "exit": res["price"], "pnl": round(pnl, 2), "at": now_s})
        self.st.s["closed"] = self.st.s["closed"][-500:]
        self.st.note(f"✓ {self.broker.name} sold {n}× {tag} @ {res['price']:.2f} ({why}) · {'+' if pnl >= 0 else '−'}${abs(pnl):.0f}")
        if p["qty"] <= 0:
            self.st.s["positions"].pop(p["key"], None)
        else:
            await self.broker.replace_stop(p)

    async def housekeeping(self, now_s: float) -> None:
        for p in list(self.st.s["positions"].values()):
            if E.flatten_due(p, now_s):
                await self._sell(p, p["qty"], 0.05, None, "15:50 ET flatten", now_s)

    async def once(self) -> None:
        now_s = time.time()
        try:
            if time.time() < getattr(self, "signed_out_until", 0.0):
                evs = []                         # signed out: keep last_error showing, no request
            else:
                evs = await self.fetch()
                self.last_ok, self.last_error = now_s, None
        except Exception as e:  # noqa: BLE001 — the stops at Webull and the 15:50 flatten do not need the feed
            self.last_error = str(e)[:200]
            evs = []
        for ev in sorted(evs, key=lambda x: x["seq"]):
            try:
                await self.handle(ev, now_s)
            except Exception as e:  # noqa: BLE001
                self.st.note(f"✗ event {ev.get('seq')} failed: {e}")
            self.st.s["since"] = max(self.st.s["since"], int(ev["seq"]))
        await self.housekeeping(now_s)
        self.st.save()

    async def run(self) -> None:
        if not (self.server and self.token and self.pub):
            self.last_error = "not connected yet — tap Connect to my FAMFOLIO on this page"
        async with httpx.AsyncClient() as http:
            self.http = http
            while True:
                if self.server and self.token and self.pub:
                    await self.once()
                await asyncio.sleep(POLL_S)


# ── the page ────────────────────────────────────────────────────────────────────────────────────────────────────────
LINK: Link | None = None


@asynccontextmanager
async def lifespan(app):
    global LINK
    LINK = Link()
    task = asyncio.create_task(LINK.run())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/pair")
async def pair(body: dict):
    """One-tap Connect: FAMFOLIO's server hands this Link its token. Checked against this Link's own pair secret."""
    k = LINK
    got = str(body.get("pair") or "")
    if not got or not hmac.compare_digest(got, k.pairing.p["secret"]):
        raise HTTPException(403, "wrong pair secret")
    token, server, pub = str(body.get("token") or ""), str(body.get("server") or "").rstrip("/"), str(body.get("pubkey") or "")
    if not token.startswith("fl_") or not server.startswith("https://"):
        raise HTTPException(400, "bad connect")
    k.pairing.p.update({"token": token, "server": server, "pubkey": pub, "name": str(body.get("name") or "")[:40], "at": time.time()})
    pin = str(body.get("panel") or "")
    if pin:
        if not (pin.isdigit() and 4 <= len(pin) <= 8):
            raise HTTPException(400, "the STOP PIN is 4-8 digits")
        k.pairing.p["panel"] = pin
    k.pairing.save()
    k.token, k.friend = token, k.pairing.p["name"]
    if not os.getenv("FAMLINK_SERVER"):
        k.server = server
    if not os.getenv("FAMLINK_PUBKEY"):
        k.pub = pub
    k.last_error, k.signed_out_until = None, 0.0
    k.st.note(f"✓ connected to FAMFOLIO{(' as ' + k.friend) if k.friend else ''}")
    k.st.save()
    return {"ok": True}


_PIN_FAILS: dict = {"n": 0, "until": 0.0}


def _check_pin(pin: str) -> None:
    """The STOP PIN guards STOP / RESUME / the Go LIVE form. 5 wrong tries lock it for 10 minutes."""
    if time.time() < _PIN_FAILS["until"]:
        raise HTTPException(429, "too many wrong PINs — try again in 10 minutes")
    want = _panel_key()
    if not want or not hmac.compare_digest(str(pin), want):
        _PIN_FAILS["n"] += 1
        if _PIN_FAILS["n"] >= 5:
            _PIN_FAILS.update(n=0, until=time.time() + 600)
        raise HTTPException(403, "wrong STOP PIN")
    _PIN_FAILS["n"] = 0


def _panel_key() -> str:
    """The STOP password: Railway's FAMLINK_PANEL_KEY, or the STOP PIN the friend picked when they tapped Connect."""
    return os.getenv("FAMLINK_PANEL_KEY") or (LINK.pairing.p.get("panel") if LINK else "") or ""


def _webull_state() -> str:
    try:
        return str(_wb().auth_status().get("state") or "IDLE") if LINK and LINK.live.has_keys else "NO KEYS"
    except Exception:  # noqa: BLE001
        return "IDLE"


@app.post("/live/keys")
async def live_keys(key: str = Form(""), secret: str = Form(""), pin: str = Form("")):
    """Step 1 of Go LIVE: save the friend's Webull App Key + Secret here (only here) and ask Webull for the approval."""
    _check_pin(pin)
    k = LINK
    key, secret = key.strip(), secret.strip()
    if not (8 <= len(key) <= 200 and 8 <= len(secret) <= 200) or any(c.isspace() for c in key + secret):
        raise HTTPException(400, "that doesn't look like a Webull App Key and App Secret — copy them again from Webull")
    if k.cfg.mode == "LIVE" and k.st.s["positions"]:
        raise HTTPException(409, "your Link holds trades on LIVE — change keys when nothing is open")
    k.live.v.update(key=key, secret=secret, savedAt=time.time())
    k.live.save()
    os.environ["WEBULL_APP_KEY"], os.environ["WEBULL_APP_SECRET"], os.environ["WEBULL_ENV"] = key, secret, "production"
    try:
        _wb().start_auth(force=True)
    except Exception as e:  # noqa: BLE001
        k.st.note(f"✗ Webull approval request failed: {e}")
    k.st.note("✓ Webull keys saved on this Link · approve the API login in the Webull app")
    k.st.save()
    return RedirectResponse("/#live", status_code=303)


@app.post("/live/approve")
async def live_approve(pin: str = Form("")):
    """Ask Webull again for the approval (the request in the app expires after 5 minutes)."""
    _check_pin(pin)
    if not LINK.live.has_keys:
        raise HTTPException(409, "add your Webull keys first")
    _wb().start_auth(force=True)
    return RedirectResponse("/#live", status_code=303)


def _switch(mode: str) -> None:
    k = LINK
    if k.st.s["positions"]:
        raise HTTPException(409, "your Link is holding a trade — switch when nothing is open (after 3:50 PM ET is easiest)")
    k.cfg = dataclasses.replace(k.cfg, mode=mode)
    k.broker = WebullBroker(k.cfg) if mode == "LIVE" else PaperBroker()
    k.live.v["mode"] = mode
    k.live.save()
    k.st.note("● LIVE: trades now go to your own Webull account" if mode == "LIVE" else "● back to PAPER: no money moves")
    k.st.save()


@app.post("/live/on")
async def live_on(pin: str = Form(""), sure: str = Form("")):
    _check_pin(pin)
    if not LINK.live.has_keys and not os.getenv("WEBULL_APP_KEY"):
        raise HTTPException(409, "add your Webull keys first")
    if _webull_state() != "READY":
        raise HTTPException(409, "Webull hasn't approved the API login yet — approve it in the Webull app, then try again")
    if not sure:
        raise HTTPException(400, "tick the box to confirm you understand real money will trade")
    _switch("LIVE")
    return RedirectResponse("/#live", status_code=303)


@app.post("/live/off")
async def live_off(pin: str = Form("")):
    _check_pin(pin)
    _switch("PAPER")
    return RedirectResponse("/#live", status_code=303)


@app.post("/live/forget")
async def live_forget(pin: str = Form("")):
    _check_pin(pin)
    k = LINK
    if k.cfg.mode == "LIVE":
        raise HTTPException(409, "go back to PAPER first")
    k.live.v.pop("key", None); k.live.v.pop("secret", None)
    k.live.save()
    for v in ("WEBULL_APP_KEY", "WEBULL_APP_SECRET"):
        os.environ.pop(v, None)
    k.st.note("✓ Webull keys removed from this Link")
    k.st.save()
    return RedirectResponse("/#live", status_code=303)


def _connect_url() -> str:
    dom = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    app_url = (os.getenv("FAMLINK_APP") or "https://dbx-zeta.vercel.app").rstrip("/")
    return f"{app_url}/famfolio/connect#u=https://{dom}&p={LINK.pairing.p['secret']}" if dom else ""


@app.get("/status")
async def status():
    """What the FAMFOLIO app shows as the LINK dot — no secrets, no account numbers."""
    k = LINK
    return {"mode": k.cfg.mode, "halted": k.st.s.get("halted"), "stopEnv": k.cfg.stopped, "feedOkAt": k.last_ok, "error": k.last_error,
            "open": len(k.st.s["positions"]), "server": k.server_status,
            "caps": {"maxContracts": k.cfg.max_contracts, "maxOrderUsd": k.cfg.max_order_usd, "dailyLossUsd": k.cfg.daily_loss_usd, "maxOpen": k.cfg.max_open}}


@app.post("/stop")
async def stop(key: str = Form(""), sell: str = Form("")):
    _check_pin(key)
    LINK.st.s["halted"] = True
    LINK.st.note("■ STOP pressed — no new trades")
    if sell:
        for p in list(LINK.st.s["positions"].values()):
            await LINK._sell(p, p["qty"], 0.05, None, "STOP + sell", time.time())
    LINK.st.save()
    return RedirectResponse("/", status_code=303)


@app.post("/resume")
async def resume(key: str = Form("")):
    _check_pin(key)
    LINK.st.s["halted"] = False
    LINK.st.note("▶ resumed")
    LINK.st.save()
    return RedirectResponse("/", status_code=303)


def _golive_card(k) -> str:
    """The GO LIVE card: keys → approve in the Webull app → switch. Each step on the STOP PIN."""
    pin = '<input name=pin type=password inputmode=numeric placeholder="STOP PIN" required style="width:110px">'
    ws = _webull_state()
    if k.cfg.mode == "LIVE":
        return f"""<div class=card id=live style="border-color:#22c55e"><b style="color:#22c55e">LIVE</b> <span class=m>· trades go to your own Webull account, within your limits.</span>
 <form method=post action=/live/off style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">{pin}<button>Back to PAPER</button></form>
 <div class=m style="font-size:12px;margin-top:6px">Switching only works when nothing is open.</div></div>"""
    if not k.live.has_keys and not os.getenv("WEBULL_APP_KEY"):
        return f"""<div class=card id=live><div style="font:600 16px system-ui;margin-bottom:6px">Go LIVE · after your paper week</div>
 <ol class=m style="margin:0 0 10px;padding-left:18px;line-height:1.7"><li>At <b>webull.com</b>: OpenAPI (API management) approved → make an <b>App Key</b> and <b>App Secret</b>.</li>
 <li>Paste them here. They stay on <b>this</b> Link only: never on FAMFOLIO, never with the desk.</li></ol>
 <form method=post action=/live/keys style="display:grid;gap:8px">
 <input name=key placeholder="Webull App Key" autocomplete=off required><input name=secret type=password placeholder="Webull App Secret" autocomplete=off required>
 <div style="display:flex;gap:8px;flex-wrap:wrap">{pin}<button>Save my keys</button></div></form></div>"""
    label = {"READY": ("✓ Webull approved", "#22c55e"), "PENDING": ("Waiting: open the Webull app and approve the API login", "#fbbf24"),
             "FAILED": ("Webull didn't approve in time — ask again", "#ef4444")}.get(ws, ("Ask Webull for the approval", "#fbbf24"))
    ready = ws == "READY"
    return f"""<div class=card id=live><div style="font:600 16px system-ui;margin-bottom:6px">Go LIVE</div>
 <div style="color:{label[1]};margin-bottom:10px">{html.escape(label[0])}</div>
 {'' if ready else f'<form method=post action=/live/approve style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">{pin}<button>Ask Webull again</button></form><div class=m style="font-size:12px;margin:-4px 0 10px">Refresh this page after you approve in the Webull app.</div>'}
 <form method=post action=/live/on style="display:grid;gap:8px;opacity:{1 if ready else .5}">
 <label class=m><input type=checkbox name=sure value=1 {'' if ready else 'disabled'}> I understand real money will trade in my Webull account, within my limits ({k.cfg.max_contracts} contract(s), ${k.cfg.max_order_usd:.0f} a trade, ${k.cfg.daily_loss_usd:.0f} daily loss).</label>
 <div style="display:flex;gap:8px;flex-wrap:wrap">{pin}<button style="background:#14532d;border-color:#22c55e" {'' if ready else 'disabled'}>Go LIVE</button></div></form>
 <form method=post action=/live/forget style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">{pin}<button>Remove my keys</button></form></div>"""


@app.get("/", response_class=HTMLResponse)
async def page():
    k = LINK
    day = E.et_day(time.time())
    pnl = sum(t["pnl"] for t in k.st.s["closed"] if t["day"] == day)
    feed_age = time.time() - k.last_ok if k.last_ok else None
    ok = feed_age is not None and feed_age < 15
    rows = "".join(f"<tr><td>{html.escape(p['symbol'])} {float(p['strike']):g}{p['right']}</td><td>{p['qty']}</td><td>{p['entry']:.2f}</td>"
                   f"<td>{'—' if not p.get('stop') else format(p['stop'], '.2f')}</td><td>{html.escape(str(p.get('setup')))}</td></tr>"
                   for p in k.st.s["positions"].values()) or "<tr><td colspan=5 class=m>nothing open</td></tr>"
    logs = "".join(f"<li><span class=m>{time.strftime('%m-%d %H:%M:%S', time.localtime(x['at']))}</span> {html.escape(x['text'])}</li>" for x in k.st.s["log"][:60])
    mode_c = "#22c55e" if k.cfg.mode == "LIVE" else "#a78bfa"
    needs = not k.token or time.time() < getattr(k, "signed_out_until", 0) or "signed out" in (k.last_error or "")
    cu = _connect_url()
    panel = ("""<div class=card><form method=post action=/stop style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
 <input name=key type=password placeholder="STOP PIN" inputmode=numeric required><label class=m><input type=checkbox name=sell value=1> also sell open positions</label>
 <button class=stop>STOP</button></form>
 <form method=post action=/resume style="margin-top:8px;display:flex;gap:8px"><input name=key type=password placeholder="STOP PIN" inputmode=numeric required><button>RESUME</button></form></div>""" if _panel_key() else
             """<div class=card><span class=m>STOP lives in your FAMFOLIO app.</span></div>""")
    golive = _golive_card(k) if (k.token and not needs) else ""
    connect = (f"""<div class=card style="border-color:#22d3ee;text-align:center;padding:22px">
 <div style="font:600 18px system-ui;margin-bottom:6px">{'Connect your Link' if not k.token else 'Reconnect your Link'}</div>
 <div class=m style="margin-bottom:16px">One tap. Your FAMFOLIO app does the rest: nothing to copy or paste.</div>
 <a href="{html.escape(cu)}" style="display:block;padding:15px;border-radius:99px;background:linear-gradient(90deg,#22d3ee,#34d399);color:#04131c;font:700 17px system-ui;text-decoration:none">Connect to my FAMFOLIO</a>
 <div class=m style="margin-top:10px;font-size:12px">Open this on the phone where you use FAMFOLIO.</div></div>""" if cu else
               """<div class=card style="border-color:#fbbf24"><b>Almost there.</b> <span class=m>In Railway open this service → Settings → Networking → <b>Generate Domain</b>, then open that address.</span></div>""") if needs else (
               f'<div class=m style="margin:-8px 0 8px">✓ connected to FAMFOLIO{(" as " + html.escape(k.friend)) if k.friend else ""}</div>')
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>FAM Link</title><style>
body{{margin:0;background:#05070d;color:#fff;font:14px/1.5 Inter,system-ui,sans-serif;padding:16px;max-width:760px;margin:auto}}
h1{{font:600 18px/1 system-ui;letter-spacing:.12em;color:#22d3ee;margin:8px 0 16px}} .m{{color:#94a3b8}} .card{{background:#0b1220;border:1px solid #1e293b;border-radius:12px;padding:14px;margin:12px 0}}
table{{width:100%;border-collapse:collapse;font:13px ui-monospace,monospace}} td,th{{padding:6px 4px;border-bottom:1px solid #1e293b;text-align:left}}
.pill{{display:inline-block;padding:3px 10px;border-radius:99px;font:600 12px system-ui}} ul{{list-style:none;padding:0;margin:0;font:12px ui-monospace,monospace}} li{{padding:3px 0}}
input,button{{font:14px system-ui;padding:8px 10px;border-radius:8px;border:1px solid #334155;background:#0f172a;color:#fff}} button{{cursor:pointer}}
.stop{{background:#7f1d1d;border-color:#ef4444}}</style></head><body>
<h1>FAM LINK</h1>
{connect}
<div class=card><span class=pill style="background:{mode_c}22;color:{mode_c}">{k.cfg.mode}</span>
 <span class=pill style="background:{'#22c55e22' if ok else '#ef444422'};color:{'#22c55e' if ok else '#ef4444'}">FEED {'OK' if ok else 'DOWN'}</span>
 {'<span class=pill style="background:#ef444422;color:#ef4444">STOPPED</span>' if k.st.s.get('halted') or k.cfg.stopped else ''}
 <p class=m>today {'+' if pnl >= 0 else '−'}${abs(pnl):.0f} · max {k.cfg.max_contracts} contract(s) / ${k.cfg.max_order_usd:.0f} a trade · daily loss limit ${k.cfg.daily_loss_usd:.0f} · size {k.size_pct:.0f}%
 {('<br><span style="color:#fca5a5">' + html.escape(k.last_error) + '</span>') if k.last_error else ''}</p></div>
<div class=card><table><tr><th>contract</th><th>qty</th><th>entry</th><th>stop</th><th>setup</th></tr>{rows}</table></div>
{panel}
{golive}
<div class=card><ul>{logs or '<li class=m>no activity yet</li>'}</ul></div>
</body></html>"""

"""FAM LINK — pure decisions + a full paper run against events signed exactly as the FAMFOLIO server signs them.

    pip install -r requirements.txt pytest && python -m pytest test_link.py -q
"""
import asyncio
import base64
import sys
import time
from pathlib import Path

from nacl.signing import SigningKey

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))

import engine as E  # noqa: E402
import link as L  # noqa: E402

SK = SigningKey(bytes(range(32)))
PUB = base64.b64encode(bytes(SK.verify_key)).decode()


def signed(ev):
    return {**ev, "sig": base64.b64encode(SK.sign(E.canonical(ev)).signature).decode()}


def ev(seq, kind, price, at, frac=1.0, closed=False, **kw):
    return signed({"seq": seq, "id": f"r:{seq}", "kind": kind, "at": int(at * 1000), "budget": "hr", "setup": "BUYZONE", "mode": "SHADOW",
                   "symbol": "SPX", "expiry": "2026-11-30", "strike": 6800.0, "right": "C", "price": price, "frac": frac, "closed": closed,
                   "stop": 2.0, "tpsSpx": [], "tpPremPct": 30, **kw})


def test_canonical_is_the_servers():
    import pytest
    famfolio = pytest.importorskip("services.famfolio")        # only inside the DBX repo
    e = {"b": 1, "a": [1, 2], "sig": "x"}
    assert E.canonical(e) == famfolio.canonical(e)


def test_ticks():
    assert E.round_tick(4.23, "SPX", up=True) == 4.3 and E.round_tick(2.21, "SPX", up=True) == 2.25
    assert E.round_tick(1.234, "QQQ", up=False) == 1.23


def test_plan_open_caps_and_refusals():
    now = time.time()
    cfg = E.Cfg(max_contracts=3, max_order_usd=1000)
    o, _ = E.plan_open(ev(1, "OPEN", 3.0, now), cfg, {"positions": {}}, 100, now)
    assert o["qty"] == 3 and o["limit"] == 3.2 and o["stop"] == 2.0      # 3 × 3.20 × 100 = 960 ≤ 1000
    o, _ = E.plan_open(ev(1, "OPEN", 3.0, now), cfg, {"positions": {}}, 50, now)
    assert o["qty"] == 1                                                    # sizePct only scales down
    assert E.plan_open(ev(1, "OPEN", 30.0, now), cfg, {"positions": {}}, 100, now)[0] is None          # one contract over the cap
    assert "old" in E.plan_open(ev(1, "OPEN", 3.0, now - 300), cfg, {"positions": {}}, 100, now)[1]   # never replays history
    assert E.plan_open(ev(1, "OPEN", 3.0, now), E.Cfg(stopped=True), {"positions": {}}, 100, now)[0] is None
    lost = {"positions": {}, "closed": [{"day": E.et_day(now), "pnl": -150}]}
    assert "daily loss" in E.plan_open(ev(1, "OPEN", 1.0, now), E.Cfg(), lost, 100, now)[1]


def test_partial_sell_never_rounds_to_all():
    st = {"positions": {"hr:SPX:2026-11-30:6800C": {"qty": 2}}}
    assert E.plan_sell(ev(2, "SELL", 4.0, 0, frac=0.6667), st)[0]["qty"] == 1
    assert E.plan_sell(ev(2, "SELL", 4.0, 0, frac=0.6667, closed=True), st)[0]["qty"] == 2


class FakeHttp:
    def __init__(self, events):
        self.events = events

    async def get(self, url, params=None, headers=None, timeout=None):
        class Res:
            status_code = 200
            text = ""

            def json(s):
                return {"status": "ACTIVE", "sizePct": 100, "events": [e for e in self.events if e["seq"] > params["since"]]}
        return Res()


def test_paper_run_follows_verifies_and_forgets_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("FAMLINK_SERVER", "https://x")
    monkeypatch.setenv("FAMLINK_TOKEN", "t")
    monkeypatch.setenv("FAMLINK_PUBKEY", PUB)
    now = time.time()
    forged = ev(3, "OPEN", 1.0, now, strike=6900.0)
    forged["price"] = 0.5                                              # tampered after signing
    evs = [ev(1, "OPEN", 3.0, now), ev(2, "SELL", 4.0, now, frac=0.5), forged]
    k = L.Link(E.Cfg(max_contracts=2, max_order_usd=1000), L.State(tmp_path), L.PaperBroker(), FakeHttp(evs))
    asyncio.run(k.once())
    pos = list(k.st.s["positions"].values())
    assert len(pos) == 1 and pos[0]["qty"] == 1                         # bought 2, the desk sold half → 1 left; forged one dropped
    assert k.st.s["closed"][0]["pnl"] == 100.0                          # (4.00 − 3.00) × 100 × 1
    assert any("signature" in x["text"] for x in k.st.s["log"])
    assert k.st.s["since"] == 3
    k2 = L.Link(E.Cfg(), L.State(tmp_path), L.PaperBroker(), FakeHttp(evs))
    assert k2.st.s["since"] == 3 and len(k2.st.s["positions"]) == 1      # state survives a restart; nothing replays
    asyncio.run(k2.once())
    assert len(k2.st.s["closed"]) == 1


def test_flatten_at_1550_without_the_feed(tmp_path):
    from datetime import datetime
    t = datetime(2026, 11, 30, 15, 51, tzinfo=E.ET).timestamp()
    assert E.flatten_due({"expiry": "2026-11-30"}, t) and not E.flatten_due({"expiry": "2026-12-01"}, t)


def test_webull_approval_lives_on_the_volume(tmp_path, monkeypatch):
    """A restart must not ask the friend to approve the Webull API login again: the token goes to /data, not /tmp."""
    monkeypatch.setenv("FAMLINK_DATA", str(tmp_path))
    monkeypatch.delenv("WEBULL_OPENAPI_TOKEN_DIR", raising=False)
    for k in ("AUTOTRADE_LIVE", "AUTOTRADE_MAX_CONTRACTS", "AUTOTRADE_MAX_ORDER_USD"):
        monkeypatch.delenv(k, raising=False)
    sys.modules.pop("webull_broker", None)
    b = L.WebullBroker(E.Cfg(mode="LIVE"))
    assert Path(b.wb.TOKEN_DIR) == tmp_path / "webull-token"
    assert b.wb._token_path().parent == tmp_path / "webull-token"
    sys.modules.pop("webull_broker", None)


def test_hello_reports_mode_and_page_only(monkeypatch):
    import link as L
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "famlink-production-1a2b.up.railway.app")
    monkeypatch.setenv("FAMLINK_TOKEN", "tok")
    h = L.Link(broker=object(), http=object()).hello()
    assert h == {"X-Link-Token": "tok", "X-Link-Mode": "PAPER", "X-Link-Url": "https://famlink-production-1a2b.up.railway.app"}
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN")
    assert "X-Link-Url" not in L.Link(broker=object(), http=object()).hello()


def test_signed_out_link_backs_off_60s():
    """12-20: a revoked token was asked 430× in 15 min — one try, then SIGNED_OUT_WAIT_S of quiet."""
    import asyncio, time
    import link as L
    calls = {"n": 0}

    class R:
        status_code = 401
        text = "Not authenticated"

    class H:
        async def get(self, *a, **k):
            calls["n"] += 1
            return R()
    k = L.Link.__new__(L.Link)
    k.server, k.token, k.pub = "https://x", "t", "p"
    k.http = H(); k.last_ok = None; k.last_error = None
    k.hello = lambda: {}
    k.st = type("S", (), {"s": {"since": 0, "positions": {}}, "save": lambda self: None, "note": lambda self, m: None})()
    async def go():
        for _ in range(5):
            await k.once()
    asyncio.run(go())
    assert calls["n"] == 1 and "signed out" in k.last_error


def test_one_tap_connect_pairs_with_the_secret_only(tmp_path, monkeypatch):
    """12-24 desk: a fresh Link has no token and shows Connect; FAMFOLIO hands it the token + STOP PIN via /pair."""
    import pytest
    from fastapi import HTTPException
    monkeypatch.delenv("FAMLINK_TOKEN", raising=False)
    monkeypatch.delenv("FAMLINK_SERVER", raising=False)
    monkeypatch.delenv("FAMLINK_PUBKEY", raising=False)
    monkeypatch.delenv("FAMLINK_PANEL_KEY", raising=False)
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "my-link.up.railway.app")
    k = L.Link(state=L.State(tmp_path), broker=L.PaperBroker())
    monkeypatch.setattr(L, "LINK", k)
    assert not k.token and k.pairing.p["secret"]
    assert "Connect to my FAMFOLIO" in asyncio.run(L.page())
    assert f"#u=https://my-link.up.railway.app&p={k.pairing.p['secret']}" in L._connect_url()
    with pytest.raises(HTTPException):
        asyncio.run(L.pair({"pair": "nope", "token": "fl_x", "server": "https://s"}))
    with pytest.raises(HTTPException):
        asyncio.run(L.pair({"pair": k.pairing.p["secret"], "token": "fl_x", "server": "https://s", "panel": "12"}))
    asyncio.run(L.pair({"pair": k.pairing.p["secret"], "token": "fl_abc", "server": "https://s", "pubkey": PUB, "name": "Jo", "panel": "4321"}))
    assert (k.token, k.server, k.pub) == ("fl_abc", "https://s", PUB) and L._panel_key() == "4321"
    assert "connected to FAMFOLIO as Jo" in asyncio.run(L.page())
    k2 = L.Link(state=L.State(tmp_path), broker=L.PaperBroker())             # survives a restart (the volume)
    assert k2.token == "fl_abc" and k2.pairing.p["secret"] == k.pairing.p["secret"]


def test_go_live_form_pin_approval_and_nothing_open(tmp_path, monkeypatch):
    """12-24 desk: Go LIVE from the Link's own page — keys stay on the Link, each step on the STOP PIN."""
    import pytest
    import types
    from fastapi import HTTPException
    for v in ("FAMLINK_TOKEN", "FAMLINK_PANEL_KEY", "FAMLINK_MODE", "WEBULL_APP_KEY", "WEBULL_APP_SECRET", "WEBULL_ENV"):
        monkeypatch.delenv(v, raising=False)
    fake = types.SimpleNamespace(state="IDLE")
    fake.start_auth = lambda force=False: fake.__setattr__("state", "PENDING")
    fake.auth_status = lambda: {"state": fake.state}
    monkeypatch.setattr(L, "_wb", lambda: fake)
    monkeypatch.setattr(L, "WebullBroker", lambda cfg: "WEBULL")
    k = L.Link(state=L.State(tmp_path), broker=L.PaperBroker())
    monkeypatch.setattr(L, "LINK", k)
    L._PIN_FAILS.update(n=0, until=0.0)
    asyncio.run(L.pair({"pair": k.pairing.p["secret"], "token": "fl_abc", "server": "https://s", "pubkey": PUB, "panel": "2468"}))
    assert "Save my keys" in asyncio.run(L.page())
    with pytest.raises(HTTPException):                                       # wrong PIN
        asyncio.run(L.live_keys(key="AK12345678", secret="SK12345678", pin="1111"))
    asyncio.run(L.live_keys(key="AK12345678", secret="SK12345678", pin="2468"))
    assert k.live.has_keys and fake.state == "PENDING" and L.os.environ["WEBULL_ENV"] == "production"
    assert oct(L.os.stat(k.live.path).st_mode & 0o777) == "0o600"
    with pytest.raises(HTTPException):                                       # not approved in the Webull app yet
        asyncio.run(L.live_on(pin="2468", sure="1"))
    fake.state = "READY"
    with pytest.raises(HTTPException):                                       # must tick "real money"
        asyncio.run(L.live_on(pin="2468", sure=""))
    k.st.s["positions"]["x"] = {"qty": 1}
    with pytest.raises(HTTPException):                                       # never switch with a trade open
        asyncio.run(L.live_on(pin="2468", sure="1"))
    k.st.s["positions"].clear()
    asyncio.run(L.live_on(pin="2468", sure="1"))
    assert k.cfg.mode == "LIVE" and k.broker == "WEBULL"
    with pytest.raises(HTTPException):                                       # keys stay while LIVE
        asyncio.run(L.live_forget(pin="2468"))
    k2 = L.Link(state=L.State(tmp_path), broker=L.PaperBroker())             # the switch survives a restart
    assert k2.cfg.mode == "LIVE"
    asyncio.run(L.live_off(pin="2468"))
    asyncio.run(L.live_forget(pin="2468"))
    assert k.cfg.mode == "PAPER" and not k.live.has_keys
    for _ in range(5):                                                        # 5 wrong PINs lock it
        with pytest.raises(HTTPException):
            asyncio.run(L.live_off(pin="0000"))
    with pytest.raises(HTTPException) as e:
        asyncio.run(L.live_off(pin="2468"))
    assert e.value.status_code == 429
    L._PIN_FAILS.update(n=0, until=0.0)

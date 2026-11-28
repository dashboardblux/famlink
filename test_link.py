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

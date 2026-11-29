"""Forward test 002 (Setup 1 alone): demo-only orders, sizing, breakeven, the 17:00 exit, missed signals, the lock on
the rule code and the pre-registered reading of the results."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quantresearch.core.config import Paths
from quantresearch.execution.router import AuditLog, Mode, OrderRouter
from quantresearch.forward import ft002 as T
from quantresearch.forward.guard import REFUSED_EVENT, DemoOnlyMt5Broker
from quantresearch.playbooks import setups as S
from quantresearch.risk.engine import RiskEngine, RiskState
from test_forward import Fake

MON = "2026-12-07"  # A Monday in winter: 08:30 New York is 13:30 UTC.


def make(tmp_path, trade_mode=0, now="2026-12-07 13:40:06", fingerprint="abc"):
    fake = Fake(trade_mode)
    b = DemoOnlyMt5Broker(symbol="XAUUSDm", module=fake, sleep=lambda s: None, magic=T.MAGIC)
    b.connect()
    clock = {"now": pd.Timestamp(now, tz="UTC")}
    test = T.ForwardTest002(Paths(tmp_path), broker=b, clock=lambda: clock["now"].to_pydatetime(), events=[], fingerprint=lambda: fingerprint)
    b.audit = test.audit.write
    test._router = OrderRouter(b, RiskEngine(T.limits(), RiskState(), news_schedule=lambda: []), test.audit, Mode.PAPER, clock=test.clock)
    test.journal.set("start", {"at": "2026-12-06T22:00:00+00:00", "equity": 1_000_000.0, "rules_fingerprint": "abc"})
    return test, fake, clock


def signal(side=1, ts="2026-12-07 13:40:00+00:00", stop=1990.0, level=2040.0):
    return S.Signal(T.SETUP, MON, side, ts, 2000.1, stop, "level_or_2r", level, {"swept": "PDL"})


def stub_frames(close_ts="2026-12-07 13:40"):
    h = np.full(30, 2005.0)
    return SimpleNamespace(arr={"m5": {"close": np.array([np.datetime64(close_ts, "ns")])}, "h1": {"h": h, "l": h - 10, "c": h - 5}})


def test_entry_is_sized_at_half_a_percent_and_tagged_with_its_own_magic(tmp_path, monkeypatch):
    test, fake, _ = make(tmp_path)
    monkeypatch.setattr(test, "frames", lambda *a, **k: stub_frames())
    monkeypatch.setattr(S, "setup1", lambda F, day: (signal(), "ok"))
    test.scan(test.now(), None)
    order = fake.sent[0]
    # Ask 2000.3, stop 1990: risk $10.30/oz; 0.5% of $1M = $5,000 -> 4.85 lots.
    assert order["magic"] == T.MAGIC and order["comment"] == T.COMMENT and order["volume"] == pytest.approx(4.85)
    assert order["sl"] == 1990.0 and order["tp"] == 2040.0  # The swing level is more than 2R away.
    t = test.journal.trades("open")[0]
    assert t["spread_entry"] == pytest.approx(0.3) and test.meta(t["ticket"])["risk"] == pytest.approx(10.3)
    assert test._day(MON)["done"] and test._day(MON)["outcome"] == "traded"


def test_target_is_2r_when_the_level_is_too_close():
    assert T.target_from(2000.0, 1, 1990.0, "level_or_2r", 2015.0) == (2020.0, "2R")
    assert T.target_from(2000.0, -1, 2010.0, "level_or_2r", 1970.0) == (1970.0, "level")
    assert T.target_from(2000.0, 1, 2001.0, "level_or_2r", None) == (None, "none")


def test_a_signal_seen_late_is_logged_and_not_chased(tmp_path, monkeypatch):
    test, fake, clock = make(tmp_path, now="2026-12-07 13:45:06")
    monkeypatch.setattr(test, "frames", lambda *a, **k: stub_frames("2026-12-07 13:45"))
    monkeypatch.setattr(S, "setup1", lambda F, day: (signal(ts="2026-12-07 13:40:00+00:00"), "ok"))  # Closed one candle ago.
    test.scan(test.now(), None)
    assert fake.sent == [] and test.journal.missed_by_reason() == {"late": 1} and test._day(MON)["done"]


def test_a_choppy_day_is_recorded_as_skipped(tmp_path, monkeypatch):
    test, fake, _ = make(tmp_path)
    monkeypatch.setattr(test, "frames", lambda *a, **k: stub_frames())
    monkeypatch.setattr(S, "setup1", lambda F, day: (None, "choppy (H1 ADX 14.2)"))
    test.scan(test.now(), None)
    ev = test.journal.events(5, ("skipped",))
    assert fake.sent == [] and ev[0]["reason"].startswith("choppy") and test._day(MON)["done"]


def test_a_risk_rejection_is_a_missed_signal(tmp_path, monkeypatch):
    test, fake, _ = make(tmp_path)
    test.router.risk.set_emergency_stop(True, "test")
    monkeypatch.setattr(test, "frames", lambda *a, **k: stub_frames())
    monkeypatch.setattr(S, "setup1", lambda F, day: (signal(), "ok"))
    test.scan(test.now(), None)
    assert fake.sent == [] and test.journal.missed_by_reason() == {"risk_rejected": 1}


@pytest.mark.parametrize("mode", [2, 1, 7])
def test_a_real_contest_or_unknown_account_gets_no_order(tmp_path, monkeypatch, mode):
    test, fake, _ = make(tmp_path, trade_mode=mode)
    monkeypatch.setattr(test, "frames", lambda *a, **k: stub_frames())
    monkeypatch.setattr(S, "setup1", lambda F, day: (signal(), "ok"))
    assert test.tick()["state"] == "alert"
    test.journal.set("alert", None)
    test._enter(MON, signal(), stub_frames(), test.now())  # Even straight to the order path.
    assert fake.sent == [] and any(e[0] == REFUSED_EVENT for e in [(r["event"], r) for r in test.audit.rows(50)])


def open_trade(test, fake, side=1, fill=2000.3, risk=10.3):
    test.journal.add_trade(ticket=55, strategy=T.SETUP, side=side, lots=4.85, signal_close_ts="2026-12-07T13:40:00+00:00", signal_close=2000.1,
                           stop=fill - side * risk, target=fill + side * 3 * risk, ref_price=fill, fill_price=fill, fill_at="2026-12-07T13:40:04+00:00",
                           spread_entry=0.3, slippage_entry=0.0)
    test.journal.set("trade:55", {"day": MON, "risk": risk, "be_moved": False, "target_kind": "level"})
    fake.open = [SimpleNamespace(ticket=55, type=0 if side > 0 else 1, volume=4.85, price_open=fill, sl=fill - side * risk, tp=fill + side * 3 * risk,
                                 profit=10.0, comment=T.COMMENT, magic=T.MAGIC)]


def m1(high):
    return pd.DataFrame({"ts": pd.date_range("2026-12-07 13:40", periods=len(high), freq="1min", tz="UTC"), "bid_high": high,
                         "ask_low": np.array(high) - 1})


def test_breakeven_moves_the_stop_to_the_fill_after_a_closed_minute_reaches_1r(tmp_path):
    test, fake, _ = make(tmp_path, now="2026-12-07 14:00:10")
    open_trade(test, fake, fill=1999.0)
    test._loader = lambda tf, a, b: m1([2005.0, 2009.0])
    test.manage_open(test.now())
    assert fake.sent == []  # Not yet at 1R (2009.3).
    test._loader = lambda tf, a, b: m1([2005.0, 2009.4])
    test.manage_open(test.now())
    mod = fake.sent[-1]
    assert mod["action"] == fake.TRADE_ACTION_SLTP and mod["sl"] == pytest.approx(1999.0) and test.meta(55)["be_moved"]


def test_breakeven_closes_at_market_if_price_is_already_back_through_the_fill(tmp_path, monkeypatch):
    test, fake, _ = make(tmp_path, now="2026-12-07 14:00:10")
    open_trade(test, fake, fill=2001.0, risk=5.0)
    test._loader = lambda tf, a, b: m1([2006.5])
    test.manage_open(test.now())  # The fake quotes bid 2000.0, below the 2001 fill.
    assert fake.sent[-1]["action"] == fake.TRADE_ACTION_DEAL and test.journal.trades("closed")[0]["exit_reason"] == "breakeven"


def test_open_trades_close_at_16_59_30_new_york(tmp_path):
    test, fake, clock = make(tmp_path, now="2026-12-07 21:59:20")  # 16:59:20 New York
    open_trade(test, fake)
    test._loader = lambda tf, a, b: m1([2001.0])
    test.manage_open(test.now())
    assert fake.sent == []
    clock["now"] = pd.Timestamp("2026-12-07 21:59:31", tz="UTC")
    test.manage_open(test.now())
    closed = test.journal.trades("closed")[0]
    assert closed["exit_reason"] == "time_1700" and fake.sent[-1]["magic"] == T.MAGIC
    assert test.meta(55)["r"] is not None


def test_a_change_to_the_rule_code_pauses_entries(tmp_path, monkeypatch):
    test, fake, _ = make(tmp_path, fingerprint="changed")
    monkeypatch.setattr(test, "frames", lambda *a, **k: stub_frames())
    monkeypatch.setattr(S, "setup1", lambda F, day: (signal(), "ok"))
    test.tick()
    assert fake.sent == [] and test.journal.get("alert")["kind"] == "rules_changed" and test.journal.missed_by_reason() == {"paused": 1}
    assert test.clear_alert()["cleared"] is False  # Cannot be cleared while the code still differs.


def test_the_pre_registered_reading():
    assert T.verdict([0.5] * 10, {"ok": None})["label"] == "too early"
    assert T.verdict([-1, 0.6] * 15, {"ok": None})["label"] == "failing"          # -0.20 average at 30
    assert T.verdict([1.25, -1.0] * 15, {"ok": True})["label"] == "holding up so far"  # +0.125
    assert T.verdict([0.1, -0.1] * 15, {"ok": True})["label"] == "inconclusive"
    assert T.verdict([1, -0.6] * 30, {"ok": True})["label"] == "holding up"         # +0.20 at 60
    assert T.verdict([1, -0.8] * 30, {"ok": True})["label"] == "failing"            # +0.10 at 60 is not enough
    assert T.verdict([1, -0.6] * 30, {"ok": False})["label"] == "failing"           # execution does not match
    assert T.verdict([-1.0] * 20, {"ok": None})["label"] == "failing"               # 20R drawdown stop


def test_fidelity_compares_live_days_with_the_replay():
    pred = {"days": [{"day": f"2027-01-{d:02d}", "side": 1, "r": 1.0} for d in range(1, 13)]}
    days = {f"2027-01-{d:02d}": {"first_scan": "x"} for d in range(1, 13)}
    trades = [{"day": f"2027-01-{d:02d}", "side": 1, "r": 0.9} for d in range(1, 11)]
    f = T.fidelity(trades, pred, days)
    assert f["matched"] == 10 and f["match_rate"] == pytest.approx(10 / 12) and f["ok"]


def test_news_schedule_has_payrolls_and_cpi_at_0830_new_york():
    t = T.scheduled_news()
    assert np.datetime64("2026-12-04T13:30", "ns") in t and np.datetime64("2027-07-14T12:30", "ns") in t  # Winter and summer time.


def test_the_pre_registration_states_the_numbers_the_code_uses():
    text = T.DOC.read_text(encoding="utf-8")
    for needle in ("0.5%", "880102", "16:59:30", "90 seconds", "−0.20R", "+0.10R", "+0.15R", "20R", "80%", "−0.15R", "five years",
                   "−0.02R", "+0.25R"):
        assert needle in text, needle


# ------------------------------------------------------------ the manual journal comparison
def test_manual_trades_take_their_side_from_the_stop_and_reject_bad_targets(tmp_path):
    from quantresearch.forward.manual import ManualJournal

    j = ManualJournal(tmp_path / "m.sqlite")
    assert j.add("2025-03-04", "09:05", "Setup 1", 2900.0, 2890.0, 2920.0, 2.0)["side"] == 1
    assert j.add("2025-03-05", "09:10", "Setup 1", 2900.0, 2905.0, None, -1.0)["side"] == -1
    with pytest.raises(ValueError):
        j.add("2025-03-06", "09:10", "Setup 1", 2900.0, 2890.0, 2880.0, 1.0)
    assert len(j.all()) == 2 and j.delete(1) and len(j.all()) == 1


def test_manual_trades_are_compared_with_the_coded_setup_on_the_same_day(tmp_path):
    import json as _json

    from quantresearch.forward.manual import ManualJournal, compare

    p = Paths(tmp_path)
    (p.research / "playbooks").mkdir(parents=True)
    rows = [{"setup": T.SETUP, "day": "2025-03-04", "status": "ok",
             "signal": {"side": 1, "signal_ts": "2025-03-04 14:05:00+00:00", "stop": 2890.0, "context": {"swept": "PDL"}},
             "trade": {"fill": 2900.0, "target": 2920.0, "exit": 2920.0, "exit_reason": "target", "r": 2.0}},
            {"setup": T.SETUP, "day": "2025-03-05", "status": "no setup"}]
    (p.research / "playbooks" / "trades_2025.json").write_text(_json.dumps(rows), encoding="utf-8")
    j = ManualJournal(tmp_path / "m.sqlite")
    j.add("2025-03-04", "09:05", "Setup 1", 2900.0, 2890.0, 2920.0, 1.0)
    j.add("2025-03-05", "09:10", "Setup 1", 2900.0, 2905.0, None, -1.0)
    out = compare(j.all(), p, lambda *a: None, [], pd.Timestamp("2026-12-01", tz="UTC"))
    a, b = out["rows"]
    assert a["coded"]["source"] == "backtest" and a["coded_r"] == 2.0 and a["same_side"] and a["manual_minus_coded_r"] == -1.0
    assert a["coded"]["signal_time_ny"] == "09:05"
    assert b["coded_r"] == 0.0 and b["manual_minus_coded_r"] == -1.0  # The code did not trade: 0R.
    s = out["summary"]
    assert s["manual_average_r"] == 0.0 and s["coded_average_r_same_days"] == 1.0 and s["difference_average_r"] == -1.0


def test_forward2_and_manual_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from quantresearch.api.server import create_app
    from quantresearch.api.services import Services
    from quantresearch.forward import plan as plan001

    monkeypatch.setenv("QR_FORWARD_TEST", "0")
    monkeypatch.setattr(plan001, "doc_commit", lambda *a: "abc123")
    svc = Services(Paths(tmp_path))
    fake = Fake(2)
    b = DemoOnlyMt5Broker(symbol="XAUUSDm", module=fake, sleep=lambda s: None, magic=T.MAGIC)
    b.connect()
    svc._forward2 = T.ForwardTest002(svc.p, broker=b, events=[], fingerprint=lambda: "abc")
    client = TestClient(create_app(svc))
    body = client.get("/api/forward2").json()
    data = body.get("data", body)
    assert data["start"] is None and data["readiness"]["checks"]["demo_account"]["ok"] is False
    r = client.post("/api/forward2/start")
    assert r.status_code == 409 and fake.sent == []
    r = client.post("/api/journal/manual", json={"date": "2030-01-02", "time_ny": "09:00", "entry": 2000, "stop": 1990, "target": 2020, "result_r": 2})
    assert r.status_code == 200
    rows = client.get("/api/journal/manual").json()
    rows = rows.get("data", rows)
    assert rows["rows"][0]["coded"]["status"] == "day not finished"
    assert client.post("/api/journal/manual", json={"date": "2030-01-02", "time_ny": "09:00", "entry": 2000, "stop": 2000, "result_r": 2}).status_code == 400
    assert client.delete(f"/api/journal/manual/{rows['rows'][0]['id']}").status_code == 200

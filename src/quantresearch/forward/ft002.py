"""Forward test 002: Setup 1 (NY Open Sweep + iFVG) alone, on the MT5 demo account. Pre-registered in
docs/forward_test_002.md; every number here is copied from that file.

    python -m quantresearch.forward.ft002 status
    python -m quantresearch.forward.ft002 start        # once
    python -m quantresearch.forward.ft002 verify       # live signal path vs the backtest's trades, on past days

The rules are the backtested code itself: `playbooks.setups.setup1` finds the signal and its stop and target rule,
on M5 bars that have closed (warehouse history plus the broker's own M1 bars). At the start the runner records a
fingerprint of setups.py and primitives.py; if either file changes afterwards, no new entry is placed and the
dashboard shows an alert. Execution mirrors `setups.simulate`: market order as the signal candle closes, the stop
at the broker, the target from the actual fill (the swing level if at least 2R away, otherwise 2R), the stop moved
to the fill once a closed M1 bar has reached 1R, and any open trade closed at 16:59:30 New York.

Orders go only to an account MT5 reports as a demo (`DemoOnlyMt5Broker`, magic 880102), through the order router and
this test's own risk engine. The test sees only its own positions and its own equity, never forward test 001's.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

from quantresearch.core.config import Paths, paths
from quantresearch.execution.router import AuditLog, Mode, OrderRequest, OrderRouter
from quantresearch.forward import plan as plan001
from quantresearch.forward.guard import DemoOnlyMt5Broker
from quantresearch.forward.journal import Journal
from quantresearch.forward.portfolio import RouterExecutor
from quantresearch.forward.runner import fomc_schedule
from quantresearch.playbooks import primitives as P
from quantresearch.playbooks import setups as S
from quantresearch.risk.engine import RiskEngine, RiskLimits, RiskState

# ---------------------------------------------------------------- the registration
TEST_ID = "forward_test_002"
DOC = plan001.REPO / "docs" / "forward_test_002.md"
SETUP = S.SETUPS[0]  # "ny_sweep_ifvg"
MAGIC = 880102
COMMENT = "fwd2:ny_sweep_ifvg"
RISK_PCT = 0.5
MIN_START_EQUITY = 50_000.0
OZ = 100.0
SCAN_DELAY_S = 5          # Wait after a 5-minute boundary for the last M1 bar to arrive.
LATE_S = 90               # An entry seen more than 90 s after its candle closed is missed, not chased.
TIME_EXIT_NY = (16, 59, 30)
HISTORY_DAYS = 120        # Bars loaded before each scan (the backtest loaded 60 days or more before each year).
CODE_FILES = ("src/quantresearch/playbooks/setups.py", "src/quantresearch/playbooks/primitives.py")

BACKTEST_AVG_R = {"full_history": -0.02, "last_two_years": 0.25}
CHECK_1, CHECK_2 = 30, 60
FAIL_AT_30 = -0.20
HOLD_AT_30 = 0.10
HOLD_AT_60 = 0.15
MAX_DRAWDOWN_R = 20.0
FIDELITY_MIN_MATCH = 0.80
FIDELITY_MIN_GAP_R = -0.15
FIDELITY_MIN_DAYS = 10
MAX_YEARS = 5

# Payrolls and CPI release dates (08:30 New York), read from the BLS schedules on 2026-11-29
# (bls.gov/schedule/news_release/empsit.htm and cpi.htm). Past releases come from ALFRED, as in the backtest.
BLS_PAYROLLS = ("2026-12-04", "2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07", "2027-06-04",
                "2027-07-02", "2027-08-06", "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03")
BLS_CPI = ("2026-12-10", "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10",
           "2027-07-14", "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10")
SCHEDULE_ENDS = date(2027, 12, 31)


def limits() -> RiskLimits:
    """This test's own risk limits. The dashboard's and forward test 001's are never read or written.

    The lot caps are high because at $1M equity and 0.5% risk, Setup 1's stops (median $17 in 2025-26) need
    about 3 lots, and 8 at the narrowest 5%. The money at risk is still 0.5% of equity per trade."""
    return RiskLimits(risk_per_trade_pct=RISK_PCT, max_daily_loss_pct=2.0, max_drawdown_pct=10.0, max_total_lots=50.0,
                      max_order_lots=50.0, max_concurrent_positions=1, max_trades_per_day=1, min_reward_risk=1.95,
                      require_stop=True, max_stop_distance_pct=5.0, max_spread_usd=1.5, max_slippage_usd=1.0,
                      max_atr_pct=3.0, news_block_before_min=15, news_block_after_min=15)


def rules_fingerprint() -> str:
    h = hashlib.sha256()
    for rel in CODE_FILES:
        h.update((plan001.REPO / rel).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


def scheduled_news() -> list[np.datetime64]:
    return [np.datetime64(S.local(date.fromisoformat(d), 8, 30, S.NY).tz_localize(None), "ns") for d in (*BLS_PAYROLLS, *BLS_CPI)]


def news_events(p: Paths) -> list:
    try:
        past = S.news_times(p)
    except Exception:
        past = []
    return sorted({*past, *scheduled_news()})


def r_of(t: dict, meta: dict) -> float | None:
    """R of a closed trade: its money result over the money at risk at the fill (so costs and swaps count)."""
    risk = meta.get("risk")
    if not risk or t.get("exit_price") is None:
        return None
    money = (t.get("profit") or 0.0) + (t.get("commission") or 0.0) + (t.get("swap") or 0.0)
    at_risk = risk * (t.get("lots") or 0.0) * OZ
    if t.get("profit") is not None and at_risk > 0:
        return float(money / at_risk)
    return float(t["side"] * (t["exit_price"] - t["fill_price"]) / risk)


def target_from(fill: float, side: int, stop: float, rule: str, level: float | None) -> tuple[float | None, str]:
    """The target the backtest would use for this fill (`setups.simulate`)."""
    risk = side * (fill - stop)
    if risk <= 0:
        return None, "none"
    if level is not None and side * (level - fill) >= S.MIN_RR * risk:
        return float(level), "level"
    if rule == "level_only":
        return None, "none"
    return float(fill + side * S.MIN_RR * risk), "2R"


def max_drawdown_r(rs: list[float]) -> float:
    if not rs:
        return 0.0
    c = np.cumsum(rs)
    return float(np.max(np.maximum.accumulate(np.r_[0.0, c])[1:] - c))


def verdict(rs: list[float], fidelity: dict) -> dict:
    """The pre-registered reading of the closed trades' R (docs/forward_test_002.md, 'Holding up or failing')."""
    n, avg = len(rs), (float(np.mean(rs)) if rs else None)
    dd = max_drawdown_r(rs)
    fid_ok = fidelity.get("ok")  # None: not measurable yet
    if dd >= MAX_DRAWDOWN_R:
        return {"label": "failing", "why": f"drawdown {dd:.1f}R reached the {MAX_DRAWDOWN_R:.0f}R stop", "final": True}
    if n >= CHECK_2:
        good = avg >= HOLD_AT_60 and sum(rs) > 0 and fid_ok is not False
        return {"label": "holding up" if good else "failing", "final": True,
                "why": f"{n} trades, average {avg:+.2f}R (needs at least {HOLD_AT_60:+.2f}R and execution matching the backtest)"}
    if n >= CHECK_1:
        if avg <= FAIL_AT_30 or fid_ok is False:
            why = f"average {avg:+.2f}R at or below {FAIL_AT_30:+.2f}R" if avg <= FAIL_AT_30 else "live execution does not match the backtest"
            return {"label": "failing", "why": why, "final": True}
        if avg >= HOLD_AT_30:
            return {"label": "holding up so far", "why": f"average {avg:+.2f}R after {n} trades; decided at {CHECK_2}", "final": False}
        return {"label": "inconclusive", "why": f"average {avg:+.2f}R after {n} trades; continues to {CHECK_2}", "final": False}
    return {"label": "too early", "why": f"{n} of {CHECK_1} closed trades", "final": False}


# ---------------------------------------------------------------- the runner
class ForwardTest002:
    def __init__(self, p: Paths | None = None, broker=None, loader=None, clock=None, events=None, fingerprint=None):
        self.p = p or paths()
        self.p.app.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(self.p.app / "forward_002.sqlite")
        self.audit = AuditLog(self.p.app / "forward_002_audit.sqlite")
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._broker, self._loader, self._router = broker, loader, None
        self._events = events
        self._fingerprint = fingerprint or rules_fingerprint
        self.lock = threading.RLock()
        self.last_error: str | None = None

    # ------------------------------------------------------------ wiring
    @property
    def broker(self) -> DemoOnlyMt5Broker:
        if self._broker is None:
            from quantresearch.execution.secrets import load_mt5_credentials

            symbol = os.environ.get("QR_FORWARD_SYMBOL") or os.environ.get("QR_MT5_SYMBOL") or "XAUUSDm"
            self._broker = DemoOnlyMt5Broker(symbol=symbol, credentials=load_mt5_credentials(), audit=self.audit.write, magic=MAGIC)
            self._broker.connect()
        self._broker.on_refused = self._refused
        if hasattr(self._broker, "own_equity"):
            self._broker.own_equity = self._own_equity if self.journal.get("start") else None
        return self._broker

    @property
    def router(self) -> OrderRouter:
        if self._router is None:
            risk = RiskEngine(limits(), RiskState(self.p.app / "forward_002_risk.sqlite"), news_schedule=fomc_schedule(self.p),
                              on_event=lambda e, d: self.audit.write(e, d))
            self._router = OrderRouter(self.broker, risk, self.audit, Mode.PAPER, clock=self.clock)
        return self._router

    def loader(self, tf: str, start, as_of) -> pd.DataFrame:
        if self._loader is not None:
            return self._loader(tf, start, as_of)
        from quantresearch.warehouse.live import LiveBars

        if not hasattr(self, "_live"):
            self._live = LiveBars(self.broker, self.p)
        return self._live.load(tf, start, None, as_of)

    def news(self) -> list:
        return self._events if self._events is not None else news_events(self.p)

    def frames(self, as_of: pd.Timestamp, since: pd.Timestamp | None = None) -> S.Frames:
        """The backtest's Frames, built from bars closed by `as_of`."""
        as_of = pd.Timestamp(as_of)
        a = pd.Timestamp(since if since is not None else as_of) - pd.Timedelta(days=HISTORY_DAYS)
        m1_from = pd.Timestamp(since if since is not None else as_of) - pd.Timedelta(days=2)

        def load(tf, _a, _b):
            return self.loader(tf, m1_from if tf == "m1" else a, as_of)
        return S.Frames(as_of.year, self.p, loader=load, events=self.news())

    def now(self) -> pd.Timestamp:
        return pd.Timestamp(self.clock())

    def _own_equity(self) -> tuple[float, float]:
        start = float(self.journal.get("start")["equity"])
        closed = sum((t["profit"] or 0) + (t["commission"] or 0) + (t["swap"] or 0) for t in self.journal.trades("closed"))
        tickets = {t["ticket"] for t in self.journal.trades("open")}
        floating = sum(float(getattr(q, "profit", 0.0)) for q in self._broker.positions() if int(q.ticket) in tickets)
        return start + closed + floating, start + closed

    def meta(self, ticket: int) -> dict:
        return self.journal.get(f"trade:{ticket}", {}) or {}

    # ------------------------------------------------------------ alerts
    def _refused(self, data: dict) -> None:
        if not self.journal.get("alert"):
            self.journal.set("alert", {"at": self.now().isoformat(), "kind": "not_a_demo_account", **data})
        self.journal.event("alert", reason="not_a_demo_account", **data)

    def clear_alert(self, note: str = "") -> dict:
        alert = self.journal.get("alert")
        if alert and alert.get("kind") == "rules_changed" and self._fingerprint() != (self.journal.get("start") or {}).get("rules_fingerprint"):
            return {"cleared": False, "reason": "the rule code still differs from the start; restore it first"}
        self.journal.set("alert", None)
        self.journal.event("alert_cleared", note=note, previous=alert)
        self.audit.write("forward_test_alert_cleared", {"note": note})
        return {"cleared": bool(alert)}

    # ------------------------------------------------------------ start
    def readiness(self) -> dict:
        checks = {}
        try:
            checks["pre_registration_committed"] = {"ok": True, "detail": plan001.doc_commit(DOC)}
        except plan001.PlanViolation as exc:
            checks["pre_registration_committed"] = {"ok": False, "detail": str(exc)}
        try:
            for rel in CODE_FILES:
                plan001.doc_commit(plan001.REPO / rel)
            checks["rule_code_committed"] = {"ok": True, "detail": f"fingerprint {self._fingerprint()[:12]}"}
        except plan001.PlanViolation as exc:
            checks["rule_code_committed"] = {"ok": False, "detail": str(exc)}
        try:
            kind = self.broker.account_type()
            info = self.broker.mt5.account_info()
            checks["demo_account"] = {"ok": kind == "demo", "detail": f"MT5 reports a {kind} account ({getattr(info, 'server', '?')})"}
            checks["hedging_account"] = {"ok": self.broker.hedging(), "detail": "positions must not net against forward test 001's"}
            eq = float(self.broker.raw_account().equity)
            checks["starting_equity"] = {"ok": eq >= MIN_START_EQUITY, "detail": f"{eq:,.2f} (minimum {MIN_START_EQUITY:,.0f})"}
        except Exception as exc:
            checks["demo_account"] = {"ok": False, "detail": f"MT5 unavailable: {type(exc).__name__}: {exc}"}
        checks["not_started"] = {"ok": self.journal.get("start") is None, "detail": "a test can be started once"}
        return {"ready": all(c["ok"] for c in checks.values()), "checks": checks}

    def start(self) -> dict:
        with self.lock:
            r = self.readiness()
            if not r["ready"]:
                raise plan001.PlanViolation("Cannot start: " + "; ".join(f"{k}: {c['detail']}" for k, c in r["checks"].items() if not c["ok"]))
            now = self.now()
            info = self.broker.mt5.account_info()
            record = {"at": now.isoformat(), "commit": r["checks"]["pre_registration_committed"]["detail"],
                      "rules_fingerprint": self._fingerprint(), "equity": float(self.broker.raw_account().equity),
                      "server": getattr(info, "server", None), "symbol": self.broker.symbol_name, "magic": MAGIC}
            self.journal.set("start", record)
            self.journal.event("started", **record)
            self.audit.write("forward_test_started", record)
            text = DOC.read_text(encoding="utf-8")
            line = (f"Started {record['at']} UTC from commit {record['commit'][:12]}, rule code fingerprint {record['rules_fingerprint'][:12]}, "
                    f"starting equity {record['equity']:,.2f} {record['symbol']} on {record['server']}.")
            DOC.write_text(text.replace("(Filled in at start: date and time UTC, commit hash, rule fingerprint, starting equity.)", line), encoding="utf-8")
            return record

    # ------------------------------------------------------------ the tick
    def tick(self) -> dict:
        with self.lock:
            start = self.journal.get("start")
            if not start:
                return {"state": "not_started"}
            now = self.now()
            paused = None
            if self._fingerprint() != start["rules_fingerprint"]:
                if not self.journal.get("alert"):
                    self.journal.set("alert", {"at": now.isoformat(), "kind": "rules_changed"})
                    self.journal.event("alert", reason="rules_changed")
                paused = "the rule code changed after the start"
            if self.journal.get("alert"):
                paused = paused or "alert: the account was not reported as a demo"
            if (self.journal.get("result") or {}).get("final"):
                paused = "decided"
            try:
                kind = self.broker.account_type()
                if kind != "demo":
                    self._refused({"action": "check", "account_type": kind})
                    return {"state": "alert", "account_type": kind}
                self.sync()
                self.manage_open(now)
                self.scan(now, paused)
                self._sample(now)
            except Exception as exc:  # Disconnected terminal or missing bars: retried next tick.
                msg = f"{type(exc).__name__}: {exc}"
                if msg != self.last_error:
                    self.journal.event("broker_unavailable", message=msg)
                self.last_error = msg
                return {"state": "broker_unavailable", "error": msg}
            self.last_error = None
            self._maybe_decide()
            return {"state": "paused" if paused else "running"}

    # ------------------------------------------------------------ signals
    def _day(self, key: str) -> dict:
        return self.journal.get(f"day:{key}", {}) or {}

    def _set_day(self, key: str, st: dict) -> None:
        self.journal.set(f"day:{key}", st)

    def scan(self, now: pd.Timestamp, paused: str | None) -> None:
        ny = now.tz_convert(S.NY)
        day = ny.date()
        if day.weekday() >= 5 or now < pd.Timestamp(self.journal.get("start")["at"]):
            return
        ws, we = S.local(day, 8, 30, S.NY), S.local(day, 10, 30, S.NY)
        boundary = now.floor("5min")
        if boundary <= ws or (now - boundary).total_seconds() < SCAN_DELAY_S:
            return
        key = str(day)
        st = self._day(key)
        if st.get("done"):
            return
        if boundary > we:  # The window is over: record why there was no trade today.
            self._close_day(key, st, day, we, now)
            return
        if st.get("scanned") and pd.Timestamp(st["scanned"]) >= boundary:
            return
        if day > SCHEDULE_ENDS:
            st.update(done=True, outcome="no_news_schedule")
            self._set_day(key, st)
            self.journal.event("skipped", SETUP, boundary.isoformat(), reason="no_news_schedule", day=key)
            return
        F = self.frames(boundary)
        closes = F.arr["m5"]["close"]
        if len(closes) == 0 or closes[-1] < Frames_t64(boundary):
            if (now - boundary).total_seconds() < LATE_S:
                return  # The broker has not delivered the candle yet.
            self.journal.event("missed", SETUP, boundary.isoformat(), reason="no_data", day=key)
            st["scanned"] = boundary.isoformat()
            self._set_day(key, st)
            return
        st.setdefault("first_scan", boundary.isoformat())
        st["scanned"] = boundary.isoformat()
        sig, why = S.setup1(F, day)
        if sig is None:
            st["last_status"] = why
            if why.startswith("choppy") or why == "no previous day":
                st.update(done=True, outcome=why)
                self.journal.event("skipped", SETUP, boundary.isoformat(), reason=why, day=key)
            self._set_day(key, st)
            return
        st["done"] = True  # One trade a day: the day's first signal is the only one, taken or not.
        st["signal_ts"] = sig.signal_ts
        self._set_day(key, st)
        sts = pd.Timestamp(sig.signal_ts)
        late = sts < boundary or (now - sts).total_seconds() > LATE_S
        self.journal.event("signal", SETUP, sig.signal_ts, day=key, side=sig.side, ref_close=sig.ref_close, stop=sig.stop,
                           target_rule=sig.target_rule, target_level=sig.target_level, seen_after_s=(now - sts).total_seconds(), context=sig.context)
        if late:
            return self._missed(key, sig, "late", seen_after_s=(now - sts).total_seconds())
        if paused:
            return self._missed(key, sig, "paused", message=paused)
        self._enter(key, sig, F, now)

    def _close_day(self, key: str, st: dict, day: date, we: pd.Timestamp, now: pd.Timestamp) -> None:
        outcome = st.get("last_status") or "no setup"
        if not st.get("first_scan"):
            try:
                sig, why = S.setup1(self.frames(we), day)
            except Exception as exc:
                sig, why = None, f"no data ({type(exc).__name__})"
            if sig is not None:  # A signal happened while the runner was not scanning.
                self.journal.event("signal", SETUP, sig.signal_ts, day=key, side=sig.side, ref_close=sig.ref_close, stop=sig.stop, context=sig.context)
                self._missed(key, sig, "not_running")
                outcome = "missed: not_running"
            else:
                outcome = why
        st.update(done=True, outcome=outcome)
        self._set_day(key, st)
        if not outcome.startswith("missed"):
            self.journal.event("skipped", SETUP, we.isoformat(), reason=outcome, day=key)

    def _missed(self, key: str, sig: S.Signal, reason: str, **extra) -> None:
        self.journal.event("missed", SETUP, sig.signal_ts, reason=reason, day=key, side=sig.side, **extra)
        st = self._day(key)
        st["outcome"] = f"missed: {reason}"
        self._set_day(key, st)

    def _enter(self, key: str, sig: S.Signal, F: S.Frames, now: pd.Timestamp) -> None:
        try:
            q = self.broker.quote()
            bid, ask = float(q.bid), float(q.ask)
            equity = float(self.broker.account().equity)
        except Exception as exc:
            return self._missed(key, sig, "broker_unavailable", message=f"{type(exc).__name__}: {exc}")
        side = sig.side
        ref = ask if side > 0 else bid
        target, kind = target_from(ref, side, sig.stop, sig.target_rule, sig.target_level)
        risk_ref = side * (ref - sig.stop)
        if risk_ref <= 0 or target is None:
            return self._missed(key, sig, "stop_wrong_side", ref=ref)
        lots = round(int(equity * RISK_PCT / 100 / (risk_ref * OZ) / 0.01 + 1e-9) * 0.01, 2)
        if lots < 0.01:
            return self._missed(key, sig, "below_min_lot", equity=equity, risk=risk_ref)
        h1 = F.arr["h1"]
        atr_h1 = P.atr(h1["h"], h1["l"], h1["c"], 14)
        atr_v = float(atr_h1[-1]) if len(atr_h1) and np.isfinite(atr_h1[-1]) else None
        self.journal.event("order", SETUP, sig.signal_ts, side=side, lots=lots, ref=ref, stop=sig.stop, target=target, bid=bid, ask=ask, equity=equity)
        res = self.router.submit(OrderRequest(side, lots, ref, sig.stop, target, COMMENT, atr_v))
        if res.status != "sent" or res.broker is None or res.broker.ticket is None:
            return self._missed(key, sig, "risk_rejected" if res.status == "rejected" else "order_failed", message=res.message, status=res.status)
        ticket = int(res.broker.ticket)
        fill = float(res.broker.price or ref)
        risk = side * (fill - sig.stop)
        tgt, kind = target_from(fill, side, sig.stop, sig.target_rule, sig.target_level)
        if tgt is not None and abs(tgt - target) > 1e-6:
            m = self.broker.modify_position(ticket, stop=sig.stop, target=tgt)
            self.journal.event("target_reset", SETUP, self.now().isoformat(), ticket=ticket, target=tgt, ok=m.ok, message=m.message)
            target = tgt if m.ok else target
        self.journal.add_trade(ticket=ticket, strategy=SETUP, side=side, lots=float(res.broker.lots or res.lots), signal_close_ts=sig.signal_ts,
                               signal_close=sig.ref_close, stop=sig.stop, target=target, ref_price=ref, fill_price=fill, fill_at=self.now().isoformat(),
                               spread_entry=ask - bid, slippage_entry=float(side * (fill - ref)))
        self.journal.set(f"trade:{ticket}", {"day": key, "risk": risk, "target_kind": kind, "be_moved": False, "signal": asdict(sig)})
        st = self._day(key)
        st.update(outcome="traded", ticket=ticket)
        self._set_day(key, st)
        self.journal.event("fill", SETUP, self.now().isoformat(), ticket=ticket, side=side, lots=res.broker.lots, price=fill, stop=sig.stop,
                           target=target, risk=risk, spread=ask - bid, slippage=float(side * (fill - ref)))

    # ------------------------------------------------------------ open trade: broker exits, breakeven, 17:00
    def sync(self) -> None:
        open_ = self.journal.trades("open")
        if not open_:
            return
        live = {int(q.ticket) for q in self.broker.positions()}
        ex = RouterExecutor(self.router)
        for t in open_:
            if t["ticket"] in live:
                continue
            d = ex.exit_details(t["ticket"], t)
            if d is None:
                continue
            meta = self.meta(t["ticket"])
            reason = {"broker_stop": "breakeven" if meta.get("be_moved") else "stop", "broker_target": "target"}.get(d["reason"], d["reason"])
            self._record_exit(t, reason, d["exit_price"], d["exit_at"], None, d)

    def _record_exit(self, t: dict, reason: str, price: float, at: str, spread: float | None, d: dict | None = None) -> None:
        d = d or self._details(t)
        self.journal.update_trade(t["ticket"], status="closed", exit_reason=reason, exit_price=price, exit_at=at, spread_exit=spread,
                                  profit=d.get("profit", float(t["side"] * (price - t["fill_price"]) * t["lots"] * OZ)),
                                  commission=d.get("commission", 0.0), swap=d.get("swap", 0.0))
        closed = next(x for x in self.journal.trades("closed") if x["ticket"] == t["ticket"])
        meta = self.meta(t["ticket"])
        meta["r"] = r_of(closed, meta)
        meta["r_price"] = float(t["side"] * (price - t["fill_price"]) / meta["risk"]) if meta.get("risk") else None
        self.journal.set(f"trade:{t['ticket']}", meta)
        self.journal.event("exit", SETUP, at, ticket=t["ticket"], reason=reason, price=price, r=meta["r"], spread=spread)

    def _details(self, t: dict) -> dict:
        try:
            return RouterExecutor(self.router).exit_details(t["ticket"], t) or {}
        except Exception:
            return {}

    def _close(self, t: dict, reason: str) -> bool:
        q = self.broker.quote()
        bid, ask = float(q.bid), float(q.ask)
        res = self.router.close(t["ticket"], COMMENT)
        if res.status != "sent":
            self.journal.event("exit_failed", SETUP, self.now().isoformat(), ticket=t["ticket"], reason=reason, message=res.message)
            return False
        price = float(res.broker.price) if res.broker and res.broker.price else (bid if t["side"] > 0 else ask)
        self._record_exit(t, reason, price, self.now().isoformat(), ask - bid)
        return True

    def manage_open(self, now: pd.Timestamp) -> None:
        for t in self.journal.trades("open"):
            meta = self.meta(t["ticket"])
            day = date.fromisoformat(meta.get("day", str(pd.Timestamp(t["fill_at"]).tz_convert(S.NY).date())))
            cut = S.local(day, 16, 59, S.NY) + pd.Timedelta(seconds=TIME_EXIT_NY[2])
            if now >= cut:
                self._close(t, "time_1700")
                continue
            if meta.get("be_moved") or not meta.get("risk"):
                continue
            fill, side, risk = t["fill_price"], t["side"], meta["risk"]
            m1 = self.loader("m1", pd.Timestamp(t["fill_at"]).floor("min"), now.floor("min"))
            if m1 is None or m1.empty:
                continue
            reached = (m1["bid_high"] >= fill + risk).any() if side > 0 else (m1["ask_low"] <= fill - risk).any()
            if not reached:
                continue
            q = self.broker.quote()
            through = (float(q.bid) <= fill) if side > 0 else (float(q.ask) >= fill)
            if through:  # Already back past the fill: the backtest exits at the next bar's open, so close now.
                self._close(t, "breakeven")
                continue
            res = self.broker.modify_position(t["ticket"], stop=fill, target=t["target"])
            self.journal.event("breakeven_moved" if res.ok else "breakeven_failed", SETUP, now.isoformat(), ticket=t["ticket"], stop=fill, message=res.message)
            if res.ok:
                meta["be_moved"] = True
                meta["be_at"] = now.isoformat()
                self.journal.set(f"trade:{t['ticket']}", meta)

    def _sample(self, now: pd.Timestamp) -> None:
        prev = self.journal.get("sampled_at")
        if prev and (now - pd.Timestamp(prev)).total_seconds() < 300:
            return
        acct = self.broker.raw_account()
        own = self.broker.account()
        self.journal.sample(now.isoformat(), float(acct.equity), float(own.equity), float(own.balance))
        self.journal.set("sampled_at", now.isoformat())

    # ------------------------------------------------------------ results
    def closed(self) -> list[dict]:
        out = []
        for t in self.journal.trades("closed"):
            meta = self.meta(t["ticket"])
            out.append({**t, "day": meta.get("day"), "risk": meta.get("risk"), "r": meta.get("r"), "r_price": meta.get("r_price"),
                        "target_kind": meta.get("target_kind"), "be_moved": meta.get("be_moved")})
        return out

    def evaluation(self, prediction: dict | None = None) -> dict:
        trades = [t for t in self.closed() if t["r"] is not None]
        rs = [float(t["r"]) for t in trades]
        fid = fidelity(trades, prediction, self.days())
        curve = [[t["exit_at"], float(v)] for t, v in zip(trades, np.cumsum(rs))] if rs else []
        return {"closed_trades": len(rs), "open_trades": len(self.journal.trades("open")),
                "win_rate": float(np.mean([r > 0 for r in rs])) if rs else None, "average_r": float(np.mean(rs)) if rs else None,
                "total_r": float(np.sum(rs)) if rs else 0.0, "max_drawdown_r": max_drawdown_r(rs), "curve_r": curve,
                "exit_reasons": pd.Series([t["exit_reason"] for t in trades]).value_counts().to_dict() if trades else {},
                "backtest_average_r": BACKTEST_AVG_R, "fidelity": fid, "verdict": verdict(rs, fid),
                "mean_spread_entry": float(np.nanmean([t["spread_entry"] for t in trades])) if trades else None,
                "mean_slippage_entry": float(np.nanmean([t["slippage_entry"] for t in trades])) if trades else None}

    def days(self) -> dict[str, dict]:
        with self.journal.lock:
            rows = self.journal.con.execute("SELECT key, value FROM state WHERE key LIKE 'day:%'").fetchall()
        return {k[4:]: json.loads(v) for k, v in rows}

    def _maybe_decide(self) -> None:
        if (self.journal.get("result") or {}).get("final"):
            return
        ev = self.evaluation(self.cached_prediction())
        v = ev["verdict"]
        start = pd.Timestamp(self.journal.get("start")["at"])
        if not v["final"] and self.now() >= start + pd.DateOffset(years=MAX_YEARS):
            v = {"label": "failing", "why": f"fewer than {CHECK_2} closed trades in {MAX_YEARS} years", "final": True}
        if v["final"]:
            self.journal.set("result", {**ev, "verdict": v, "final": True, "decided_at": self.now().isoformat()})
            self.journal.event("decided", label=v["label"], why=v["why"])
            self.audit.write("forward_test_decided", {"label": v["label"]})

    # ------------------------------------------------------------ the backtest on the same days
    def cached_prediction(self) -> dict | None:
        path = self.p.app / "forward_002_prediction.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def prediction(self, force: bool = False) -> dict | None:
        """The backtest's own code (setup1 + simulate) on the same bars, for every weekday since the start."""
        start = self.journal.get("start")
        if not start:
            return None
        cached = self.cached_prediction()
        now = self.now()
        if cached and not force and (now - pd.Timestamp(cached["computed_at"])).total_seconds() < 3600:
            return cached
        t0 = pd.Timestamp(start["at"])
        rows = replay_days(self, t0, now)
        rs = [r["r"] for r in rows if r.get("r") is not None]
        out = {"computed_at": now.isoformat(), "days": rows, "trades": len(rs), "average_r": float(np.mean(rs)) if rs else None,
               "win_rate": float(np.mean([r > 0 for r in rs])) if rs else None, "total_r": float(np.sum(rs)) if rs else 0.0}
        (self.p.app / "forward_002_prediction.json").write_text(json.dumps(out, default=str, indent=1), encoding="utf-8")
        return out

    def status(self) -> dict:
        start = self.journal.get("start")
        pred = self.cached_prediction()
        result = self.journal.get("result")
        return {"test_id": TEST_ID, "setup": SETUP, "magic": MAGIC, "start": start, "alert": self.journal.get("alert"),
                "readiness": None if start else self.readiness(), "evaluation": (result if result else self.evaluation(pred)) if start else None,
                "prediction": pred, "trades": self.closed() + self.journal.trades("open"), "days": self.days(),
                "events": self.journal.events(150), "counts": self.journal.counts(), "missed": self.journal.missed_by_reason(),
                "last_error": self.last_error, "news_schedule_ends": str(SCHEDULE_ENDS),
                "rules": {"risk_pct": RISK_PCT, "checkpoints": [CHECK_1, CHECK_2], "fail_at_30": FAIL_AT_30, "hold_at_30": HOLD_AT_30,
                          "hold_at_60": HOLD_AT_60, "max_drawdown_r": MAX_DRAWDOWN_R, "late_s": LATE_S, "max_years": MAX_YEARS}}


def Frames_t64(ts: pd.Timestamp) -> np.datetime64:
    return np.datetime64(pd.Timestamp(ts).tz_convert("UTC").tz_localize(None), "ns")


def replay_days(test: ForwardTest002, t0: pd.Timestamp, now: pd.Timestamp) -> list[dict]:
    first = t0.tz_convert(S.NY).date()
    last = now.tz_convert(S.NY).date()
    days = [d.date() for d in pd.bdate_range(first, last)]
    if not days:
        return []
    F = test.frames(now, since=t0)
    out = []
    for day in days:
        if S.local(day, 10, 30, S.NY) > now:
            continue
        if day == first and S.local(day, 8, 30, S.NY) < t0:
            continue  # The start came after that day's window opened.
        sig, why = S.setup1(F, day)
        row = {"day": str(day), "status": why}
        if sig is not None:
            res = S.simulate(F, sig) or {}
            row.update(signal_ts=sig.signal_ts, side=sig.side, stop=sig.stop, status=res.get("skipped", "ok" if res else "no M1 data"),
                       **{k: res.get(k) for k in ("fill", "target", "exit", "exit_reason", "exit_ts", "r", "risk")})
        out.append(row)
    return out


def fidelity(trades: list[dict], prediction: dict | None, days: dict[str, dict]) -> dict:
    """Does the live demo trade the days the backtest code trades, with similar results?"""
    if not prediction:
        return {"ok": None, "note": "the replay has not run yet"}
    rep = {r["day"]: r for r in prediction.get("days", []) if r.get("r") is not None}
    ran = {d for d, st in days.items() if st.get("first_scan")}
    live = {t["day"]: t for t in trades}
    both_days = sorted(d for d in rep if d in ran)
    matched = [d for d in both_days if d in live and int(live[d]["side"]) == int(rep[d]["side"])]
    gaps = [float(live[d]["r"]) - float(rep[d]["r"]) for d in matched]
    extra = sorted(d for d in live if d not in rep)
    out = {"replay_trade_days_while_running": len(both_days), "matched": len(matched), "live_only_days": extra,
           "replay_only_days": [d for d in both_days if d not in live], "mean_r_gap": float(np.mean(gaps)) if gaps else None}
    if len(both_days) < FIDELITY_MIN_DAYS:
        out.update(ok=None, note=f"needs {FIDELITY_MIN_DAYS} replay trade days while the runner was on")
        return out
    rate = len(matched) / len(both_days)
    out.update(match_rate=rate, ok=bool(rate >= FIDELITY_MIN_MATCH and (out["mean_r_gap"] is None or out["mean_r_gap"] >= FIDELITY_MIN_GAP_R)))
    return out


def verify(days: int = 60, p: Paths | None = None) -> dict:
    """The live signal path against the backtest's recorded trades, on past days, from the warehouse alone.

    For each day with a recorded Setup 1 signal: (1) Frames built the live way (HISTORY_DAYS of bars closed by the
    signal candle's close) give the same signal; (2) with bars only to one candle earlier there is no signal yet."""
    from quantresearch.playbooks.examples import load_trades
    from quantresearch.warehouse.store import load_bars

    p = p or paths()
    rows = [r for r in load_trades(p.research / "playbooks") if r["setup"] == SETUP and r.get("signal")]
    rows = sorted(rows, key=lambda r: r["day"])[-days:]
    events = news_events(p)
    test = ForwardTest002.__new__(ForwardTest002)
    test.p, test._events = p, events
    test._loader = lambda tf, a, b: load_bars(tf, a, None, b, p=p)
    test.loader = test._loader
    same, early, out = 0, 0, []
    for r in rows:
        day, s = date.fromisoformat(r["day"]), r["signal"]
        ts = pd.Timestamp(s["signal_ts"])
        sig, why = S.setup1(ForwardTest002.frames(test, ts), day)
        ok = sig is not None and sig.signal_ts == s["signal_ts"] and sig.side == s["side"] and abs(sig.stop - s["stop"]) < 1e-6 \
            and (sig.target_level == s["target_level"] or (sig.target_level is not None and s["target_level"] is not None and abs(sig.target_level - s["target_level"]) < 1e-6))
        sig2, _ = S.setup1(ForwardTest002.frames(test, ts - pd.Timedelta(minutes=5)), day)
        same += ok
        early += sig2 is None
        out.append({"day": r["day"], "same_signal": ok, "no_signal_one_candle_earlier": sig2 is None, "live": None if sig is None else asdict(sig), "why": why})
    return {"days": len(rows), "same_signal": same, "no_early_signal": early, "rows": out}


def loop(test: ForwardTest002, stop: threading.Event, every_s: float = 15.0) -> None:
    """The API's background worker. Never raises."""
    last = 0.0
    import time as _t

    while not stop.is_set():
        try:
            if test.journal.get("start"):
                test.tick()
                if _t.monotonic() - last > 3600:
                    last = _t.monotonic()
                    test.prediction()
        except Exception as exc:
            test.last_error = f"{type(exc).__name__}: {exc}"
        stop.wait(every_s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Forward test 002: Setup 1 on the MT5 demo account.")
    ap.add_argument("command", choices=["status", "start", "tick", "predict", "verify"])
    ap.add_argument("--days", type=int, default=60)
    args = ap.parse_args(argv)
    if args.command == "verify":
        out = verify(args.days)
        print(json.dumps({k: v for k, v in out.items() if k != "rows"}, indent=1))
        for r in out["rows"]:
            if not (r["same_signal"] and r["no_signal_one_candle_earlier"]):
                print("MISMATCH", r["day"], r["why"], r["live"] and r["live"]["signal_ts"])
        return 0
    test = ForwardTest002()
    out = {"start": test.start, "tick": test.tick, "predict": lambda: test.prediction(force=True), "status": test.status}[args.command]()
    print(json.dumps(out, indent=1, default=str)[:20000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

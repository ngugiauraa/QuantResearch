"""The trader's own manual demo trades, next to what the coded Setup 1 did on the same day.

Each manual trade: date, time (New York), setup, entry, stop, target, result in R, optional notes. The side follows
from the stop (below the entry: long). For each date the comparison shows:
  - the coded Setup 1 on that day: from the backtest's recorded trades (data/research/playbooks) up to their end,
    after that from the same code (`setup1` + `simulate`) run on the warehouse plus broker bars;
  - forward test 002's live demo trade that day, if any.
So the question "does my discretion beat the mechanical rules?" is answered on the same days. A day the code did not
trade counts as 0R for the code.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from quantresearch.core.config import Paths
from quantresearch.playbooks import setups as S

FIELDS = ("id", "date", "time_ny", "setup", "side", "entry", "stop", "target", "result_r", "notes", "created_at")


class ManualJournal:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.con = sqlite3.connect(str(path), check_same_thread=False)
        self.con.execute("CREATE TABLE IF NOT EXISTS manual(id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, time_ny TEXT, setup TEXT, side INTEGER, "
                         "entry REAL, stop REAL, target REAL, result_r REAL, notes TEXT, created_at TEXT)")
        self.con.commit()

    def add(self, date_: str, time_ny: str, setup: str, entry: float, stop: float, target: float | None, result_r: float, notes: str = "") -> dict:
        day = date.fromisoformat(date_)
        datetime.strptime(time_ny, "%H:%M")
        if entry == stop:
            raise ValueError("entry and stop cannot be equal")
        side = 1 if stop < entry else -1
        if target is not None and side * (target - entry) <= 0:
            raise ValueError("the target is on the wrong side of the entry")
        with self.lock:
            cur = self.con.execute("INSERT INTO manual(date,time_ny,setup,side,entry,stop,target,result_r,notes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (str(day), time_ny, setup.strip() or "unspecified", side, float(entry), float(stop),
                                    None if target is None else float(target), float(result_r), notes, datetime.now(timezone.utc).isoformat()))
            self.con.commit()
        return self.get(int(cur.lastrowid))

    def get(self, id_: int) -> dict | None:
        with self.lock:
            row = self.con.execute(f"SELECT {','.join(FIELDS)} FROM manual WHERE id=?", (id_,)).fetchone()
        return dict(zip(FIELDS, row)) if row else None

    def all(self) -> list[dict]:
        with self.lock:
            rows = self.con.execute(f"SELECT {','.join(FIELDS)} FROM manual ORDER BY date, time_ny").fetchall()
        return [dict(zip(FIELDS, r)) for r in rows]

    def delete(self, id_: int) -> bool:
        with self.lock:
            n = self.con.execute("DELETE FROM manual WHERE id=?", (id_,)).rowcount
            self.con.commit()
        return n > 0


def backtest_day(p: Paths, day: str) -> dict | None:
    """The recorded backtest result for Setup 1 on a day, or None if the recorded trades do not cover it."""
    f = p.research / "playbooks" / f"trades_{day[:4]}.json"
    if not f.exists():
        return None
    rows = [r for r in json.loads(f.read_text(encoding="utf-8")) if r["setup"] == S.SETUPS[0]]
    if not rows or day > max(r["day"] for r in rows):
        return None
    r = next((r for r in rows if r["day"] == day), None)
    if r is None:
        return {"source": "backtest", "status": "not a trading day"}
    return _coded(r.get("signal"), r.get("trade"), r["status"], "backtest")


def _coded(sig: dict | None, trade: dict | None, status: str, source: str) -> dict:
    out = {"source": source, "status": status}
    if sig:
        out.update(side=sig["side"], signal_ts=sig["signal_ts"],
                   signal_time_ny=str(pd.Timestamp(sig["signal_ts"]).tz_convert(S.NY).strftime("%H:%M")), stop=sig["stop"],
                   swept=(sig.get("context") or {}).get("swept"))
    if trade and "r" in trade:
        out.update(entry=trade["fill"], target=trade["target"], exit=trade["exit"], exit_reason=trade["exit_reason"], r=trade["r"])
    return out


def replay_day(frames_for, day: str) -> dict:
    """The coded Setup 1 on one day, from `frames_for(as_of, since)` (the forward test's bar source)."""
    d = date.fromisoformat(day)
    end = S.local(d, 17, 0, S.NY)
    F = frames_for(end, S.local(d, 0, 0, S.NY))
    sig, why = S.setup1(F, d)
    if sig is None:
        return {"source": "replay", "status": why}
    res = S.simulate(F, sig) or {}
    from dataclasses import asdict

    return _coded(asdict(sig), res if "r" in res else None, res.get("skipped", "ok"), "replay")


def compare(manual: list[dict], p: Paths, frames_for, live_trades: list[dict], now: pd.Timestamp, cache: dict | None = None) -> dict:
    cache = cache if cache is not None else {}
    live = {t.get("day"): t for t in live_trades if t.get("day")}
    rows = []
    for m in manual:
        day = m["date"]
        coded = backtest_day(p, day)
        if coded is None:
            if S.local(date.fromisoformat(day), 17, 0, S.NY) > now:
                coded = {"source": "replay", "status": "day not finished"}
            elif day in cache:
                coded = cache[day]
            else:
                try:
                    coded = replay_day(frames_for, day)
                    cache[day] = coded
                except Exception as exc:
                    coded = {"source": "replay", "status": f"no data ({type(exc).__name__}: {exc})"}
        lt = live.get(day)
        status = str(coded.get("status", ""))
        coded_r = coded["r"] if coded.get("r") is not None else (None if status == "day not finished" or status.startswith("no data") else 0.0)
        rows.append({**m, "coded": coded, "coded_r": coded_r, "live_002": None if lt is None else {"r": lt.get("r"), "side": lt.get("side"), "exit_reason": lt.get("exit_reason")},
                     "same_side": (coded.get("side") == m["side"]) if coded.get("side") is not None else None,
                     "manual_minus_coded_r": None if coded_r is None else float(m["result_r"] - coded_r)})
    both = [r for r in rows if r["coded_r"] is not None]
    mr = [r["result_r"] for r in both]
    cr = [r["coded_r"] for r in both]
    summary = {"manual_trades": len(rows), "compared_days": len(both),
               "manual_average_r": float(np.mean(mr)) if mr else None, "coded_average_r_same_days": float(np.mean(cr)) if cr else None,
               "manual_total_r": float(np.sum(mr)) if mr else 0.0, "coded_total_r_same_days": float(np.sum(cr)) if cr else 0.0,
               "days_coded_also_traded": sum(1 for r in both if r["coded"].get("r") is not None),
               "same_side_days": sum(1 for r in both if r["same_side"]),
               "manual_better_days": sum(1 for r in both if r["manual_minus_coded_r"] > 0),
               "manual_worse_days": sum(1 for r in both if r["manual_minus_coded_r"] < 0)}
    if len(both) >= 2:
        d = np.array([r["manual_minus_coded_r"] for r in both])
        summary["difference_average_r"] = float(d.mean())
        summary["difference_standard_error"] = float(d.std(ddof=1) / np.sqrt(len(d)))
    return {"rows": rows, "summary": summary}


def frames_source(test):
    """Frames from the forward test's live bar source, or from the warehouse alone when MT5 is not available."""
    def frames_for(as_of, since):
        try:
            return test.frames(as_of, since=since)
        except Exception:
            from quantresearch.warehouse.store import load_bars

            a = pd.Timestamp(since) - pd.Timedelta(days=120)
            m1_from = pd.Timestamp(since) - pd.Timedelta(days=2)
            return S.Frames(pd.Timestamp(as_of).year, test.p, loader=lambda tf, _a, _b: load_bars(tf, m1_from if tf == "m1" else a, None, as_of, p=test.p),
                            events=test.news())
    return frames_for

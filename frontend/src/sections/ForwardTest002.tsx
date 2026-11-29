"use client";
import { useState } from "react";
import { api, fmt, useFetch, when } from "@/lib/api";
import { ValueChart } from "@/components/PriceChart";
import { Card, ErrorBox, Loading, Notice, Pill, Stat, Table } from "@/components/ui";

const pts = (rows?: [string, number][]) => (rows ?? []).map(([t, v]) => ({ time: Math.floor(Date.parse(t) / 1000), value: v }));
const ny = (iso?: string) => (iso ? new Date(iso).toLocaleString("en-GB", { timeZone: "America/New_York", dateStyle: "short", timeStyle: "short" }) : "–");
const rTone = (r?: number | null) => (r == null ? "warn" : r > 0 ? "ok" : r < 0 ? "bad" : "warn");
const VERDICT_TONE: Record<string, string> = { "holding up": "up", "holding up so far": "up", failing: "down" };

/** Forward test 002: Setup 1 alone on the MT5 demo account (docs/forward_test_002.md), next to the backtest code on the same days. */
export function Forward002() {
  const f = useFetch("/api/forward2", 15000);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const d = f.data;
  const post = async (path: string, body?: unknown) => {
    setError(null);
    setBusy(true);
    try {
      await api(path, { method: "POST", body });
      await f.reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  if (f.loading && !d) return <Loading />;
  const ev = d?.evaluation, pred = d?.prediction, v = ev?.verdict, fid = ev?.fidelity;
  const bt = ev?.backtest_average_r ?? { full_history: -0.02, last_two_years: 0.25 };
  const predCurve: [string, number][] = [];
  let acc = 0;
  for (const r of pred?.days ?? []) if (r.r != null) { acc += r.r; predCurve.push([r.exit_ts ?? r.day, acc]); }
  return (
    <>
      <ErrorBox error={f.error ?? error} />
      {d?.alert && (
        <div className="error" role="alert" style={{ fontWeight: 600 }}>
          {d.alert.kind === "rules_changed"
            ? <>The Setup 1 rule code (setups.py or primitives.py) changed after the start. No new entries until it is restored.</>
            : <>Orders refused: MT5 reported a {d.alert.account_type ?? "non-demo"} account at {when(d.alert.at)}. Nothing was sent and the test is paused.</>}
          <div style={{ marginTop: 8 }}><button className="btn" disabled={busy} onClick={() => post("/api/forward2/clear-alert", { note: "cleared from the dashboard" })}>Clear alert</button></div>
        </div>
      )}
      <Notice>
        Setup 1 (NY Open Sweep + iFVG) alone, exactly as backtested, on the MT5 <b>demo</b> account: 0.5% risk, one trade a day, breakeven at 1R, closed by
        16:59:30 New York. Its own magic number (880102), journal and equity, kept apart from forward test 001. Pre-registered in docs/forward_test_002.md:
        judged after 30 and 60 closed trades (about two and four years at the backtest&apos;s 15 trades a year). Live trading stays off.
      </Notice>
      {!d?.start ? (
        <Card title="Not started">
          <Table columns={["Check", "OK", "Detail"]} rows={Object.entries(d?.readiness?.checks ?? {}).map(([k, c]: [string, any]) => [
            k.replace(/_/g, " "), c.ok ? <Pill key="o" tone="ok">yes</Pill> : <Pill key="o" tone="bad">no</Pill>, c.detail])} />
          <div style={{ marginTop: 10 }}>
            <button className="btn primary" disabled={busy || !d?.readiness?.ready} onClick={() => post("/api/forward2/start")}>Start forward test 002</button>
          </div>
        </Card>
      ) : (
        <>
          <div className="grid">
            <Stat label="Started" value={when(d.start.at)} sub={`equity ${fmt(d.start.equity, 0)}`} />
            <Stat label="Closed trades" value={fmt(ev?.closed_trades, 0)} sub={`${fmt(ev?.open_trades, 0)} open; checkpoints at 30 and 60`} />
            <Stat label="Win rate" value={ev?.win_rate == null ? "–" : `${fmt(ev.win_rate * 100, 0)}%`} sub="trades above 0R" />
            <Stat label="Average R (live)" value={ev?.average_r == null ? "–" : fmt(ev.average_r, 2)} tone={(ev?.average_r ?? 0) >= 0 ? "up" : "down"}
              sub={`backtest ${fmt(bt.full_history, 2)} full history, ${fmt(bt.last_two_years, 2)} last two years`} />
            <Stat label="Backtest code, same days" value={pred?.average_r == null ? "–" : fmt(pred.average_r, 2)} sub={`${fmt(pred?.trades ?? 0, 0)} trades${pred ? `, computed ${when(pred.computed_at)}` : ""}`} />
            <Stat label="Reading" value={v?.label ?? "–"} tone={(VERDICT_TONE[v?.label] as any) ?? "warn"} sub={v?.why} />
          </div>
          <div className="grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(320px, 1fr))" }}>
            <Card title="Running R (live demo)">{ev?.curve_r?.length > 1 ? <ValueChart points={pts(ev.curve_r)} height={220} /> : <div className="muted">Needs two closed trades.</div>}</Card>
            <Card title="Running R (backtest code on the same days)">{predCurve.length > 1 ? <ValueChart points={pts(predCurve)} color="#22c55e" height={220} /> : <div className="muted">Needs two replayed trades.</div>}</Card>
          </div>
          <Card title="Execution check (live vs the backtest code)">
            <Table columns={["Measure", "Value"]} rows={[
              ["Replay trade days while the runner was on", fmt(fid?.replay_trade_days_while_running ?? 0, 0)],
              ["Traded live the same day and direction", `${fmt(fid?.matched ?? 0, 0)}${fid?.match_rate != null ? ` (${fmt(fid.match_rate * 100, 0)}%, needs 80%)` : ""}`],
              ["Average live R minus replay R", fid?.mean_r_gap == null ? "–" : `${fmt(fid.mean_r_gap, 2)} (needs −0.15 or better)`],
              ["Mean spread / slippage at entry", `${fmt(ev?.mean_spread_entry, 3)} / ${fmt(ev?.mean_slippage_entry, 3)}`],
              ["Passes", fid?.ok == null ? (fid?.note ?? "not yet") : fid.ok ? "yes" : "no"],
            ]} />
          </Card>
          <Card title="Trades (live demo)">
            <Table columns={["Day", "Side", "Lots", "Filled (NY)", "Fill", "Stop", "Target", "Spread", "Exit (NY)", "Exit", "Reason", "R"]}
              rows={(d.trades ?? []).slice().reverse().map((t: any) => [t.day ?? "–", t.side > 0 ? "long" : "short", fmt(t.lots), ny(t.fill_at), fmt(t.fill_price), fmt(t.stop),
                fmt(t.target), fmt(t.spread_entry, 2), t.exit_at ? ny(t.exit_at) : "open", fmt(t.exit_price), t.exit_reason ?? "–",
                <Pill key="r" tone={rTone(t.r) as any}>{t.r == null ? "–" : fmt(t.r, 2)}</Pill>])} empty="No trades yet." />
          </Card>
          <Card title="Days (latest first): traded, skipped and why">
            <Table columns={["Day", "Outcome", "Signal (UTC)", "Backtest code that day"]} rows={Object.entries(d.days ?? {}).sort((a, b) => b[0].localeCompare(a[0])).slice(0, 60).map(([day, s]: [string, any]) => {
              const p = (pred?.days ?? []).find((r: any) => r.day === day);
              return [day, s.outcome ?? s.last_status ?? "scanning", s.signal_ts ? when(s.signal_ts) : "–", p ? (p.r != null ? `${p.side > 0 ? "long" : "short"} ${fmt(p.r, 2)}R (${p.exit_reason})` : p.status) : "–"];
            })} empty="No trading day yet." />
            <div className="muted" style={{ marginTop: 8 }}>Missed: {Object.entries(d.missed ?? {}).map(([k, n]) => `${k.replace(/_/g, " ")} ${n}`).join(", ") || "none"}.</div>
          </Card>
        </>
      )}
      <Card title="Journal (latest first)">
        <Table columns={["Time", "Bar", "Event", "Detail"]} rows={(d?.events ?? []).slice(0, 80).map((e: any) => [
          when(e.at), e.bar_time ? when(e.bar_time) : "–", e.kind,
          e.reason ?? e.message ?? (e.r != null ? `R ${fmt(e.r, 2)}` : e.price ? `price ${fmt(e.price)}` : e.side ? (e.side > 0 ? "long" : "short") : "")])} empty="Nothing recorded yet." />
        {d?.last_error && <div className="muted" style={{ marginTop: 8 }}>Last problem: {d.last_error}</div>}
      </Card>
    </>
  );
}

const EMPTY = { date: "", time_ny: "", setup: "Setup 1", entry: "", stop: "", target: "", result_r: "", notes: "" };

/** The trader's manual demo trades, each next to what the coded Setup 1 did that day. */
export function ManualVsCoded() {
  const f = useFetch("/api/journal/manual");
  const [form, setForm] = useState<Record<string, string>>(EMPTY);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const s = f.data?.summary;
  const num = (x: string) => (x.trim() === "" ? null : Number(x));
  const add = async () => {
    setError(null);
    setBusy(true);
    try {
      await api("/api/journal/manual", { method: "POST", body: { ...form, entry: num(form.entry), stop: num(form.stop), target: num(form.target), result_r: num(form.result_r) } });
      setForm(EMPTY);
      await f.reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const remove = async (id: number) => {
    setBusy(true);
    try {
      await api(`/api/journal/manual/${id}`, { method: "DELETE" });
      await f.reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const field = (k: string, label: string, type = "text", width = 110) => (
    <label key={k} className="muted" style={{ display: "flex", flexDirection: "column", gap: 2 }}>{label}
      <input type={type} value={form[k]} style={{ width }} step="any" onChange={(e) => setForm({ ...form, [k]: e.target.value })} /></label>
  );
  return (
    <>
      <ErrorBox error={f.error ?? error} />
      <Notice>
        Log your own manual demo trades. Each one is shown next to what the coded Setup 1 did that day (the backtest&apos;s recorded trades up to 27 Nov 2026, the same
        code on broker bars after that) and forward test 002&apos;s live trade, if any. A day the code did not trade counts as 0R for the code. Side follows from the stop.
      </Notice>
      <Card title="Add a manual trade">
        <div className="row form-row" style={{ flexWrap: "wrap", gap: 8, alignItems: "flex-end" }}>
          {field("date", "Date", "date", 140)}{field("time_ny", "Time (New York)", "time", 100)}{field("setup", "Setup", "text", 130)}
          {field("entry", "Entry", "number")}{field("stop", "Stop", "number")}{field("target", "Target", "number")}{field("result_r", "Result (R)", "number", 90)}
          {field("notes", "Notes", "text", 220)}
          <button className="btn primary" disabled={busy || !form.date || !form.time_ny || !form.entry || !form.stop || form.result_r === ""} onClick={add}>Add</button>
        </div>
      </Card>
      {f.loading && !f.data ? <Loading /> : (
        <>
          <div className="grid">
            <Stat label="Manual trades" value={fmt(s?.manual_trades ?? 0, 0)} sub={`${fmt(s?.compared_days ?? 0, 0)} days compared`} />
            <Stat label="Your average R" value={s?.manual_average_r == null ? "–" : fmt(s.manual_average_r, 2)} tone={(s?.manual_average_r ?? 0) >= 0 ? "up" : "down"} sub={`total ${fmt(s?.manual_total_r ?? 0, 2)}R`} />
            <Stat label="Coded Setup 1, same days" value={s?.coded_average_r_same_days == null ? "–" : fmt(s.coded_average_r_same_days, 2)} sub={`traded ${fmt(s?.days_coded_also_traded ?? 0, 0)} of those days, same side on ${fmt(s?.same_side_days ?? 0, 0)}`} />
            <Stat label="You minus the code" value={s?.difference_average_r == null ? "–" : `${fmt(s.difference_average_r, 2)}R`} tone={(s?.difference_average_r ?? 0) >= 0 ? "up" : "down"}
              sub={s?.difference_standard_error != null ? `± ${fmt(s.difference_standard_error, 2)} standard error; better on ${s.manual_better_days}, worse on ${s.manual_worse_days} days` : "needs two compared days"} />
          </div>
          <Card title="Your trades vs the coded Setup 1">
            <Table columns={["Date", "Time (NY)", "Setup", "Side", "Entry", "Stop", "Target", "Your R", "Code that day", "Code R", "002 live R", "You − code", ""]}
              rows={(f.data?.rows ?? []).slice().reverse().map((r: any) => [r.date, r.time_ny, r.setup, r.side > 0 ? "long" : "short", fmt(r.entry), fmt(r.stop), fmt(r.target),
                <Pill key="m" tone={rTone(r.result_r) as any}>{fmt(r.result_r, 2)}</Pill>,
                r.coded?.side != null ? `${r.coded.side > 0 ? "long" : "short"} at ${r.coded.signal_time_ny ?? "?"} NY${r.coded.entry ? `, fill ${fmt(r.coded.entry)}, ${r.coded.exit_reason}` : ` (${r.coded.status})`}` : r.coded?.status,
                r.coded_r == null ? "–" : fmt(r.coded_r, 2), r.live_002?.r == null ? "–" : fmt(r.live_002.r, 2),
                r.manual_minus_coded_r == null ? "–" : <Pill key="d" tone={rTone(r.manual_minus_coded_r) as any}>{fmt(r.manual_minus_coded_r, 2)}</Pill>,
                <button key="x" className="btn" disabled={busy} onClick={() => remove(r.id)}>Delete</button>])} empty="No manual trades logged yet." />
          </Card>
        </>
      )}
    </>
  );
}

"use client";

import { useEffect, useState } from "react";
import { getJson, postJson } from "../lib/api";

type Position = { symbol: string; quantity: number; average_price: number };
type Entry = {
  strategy_id: string; market: string; kind: string; mode: string; schedule: string;
  priority: number; version: number; parameters: string | null; auto_approve: boolean;
  universe: string[]; analysts: string[]; overrides: string[];
  budget: Record<string, number>; sleeve: Position[]; manual: Position[];
  pending: { id: string; proposed_parameters: object }[];
  changes: { at: string; actor: string; before: object; after: object }[];
  score: { validation_status: string; return_pct: number; benchmarks: Record<string, number>; warnings: string[] } | null;
  daily: { orders: Record<string, number>; observations: Record<string, number> } | null;
};

function positions(rows: Position[]) {
  return rows.map(p => p.symbol + " " + p.quantity + " @ $" + p.average_price.toFixed(2)).join(", ") || "None";
}

function totals(counts: Record<string, number>) {
  return Object.entries(counts).map(([k,v]) => k + " " + v).join(", ") || "None";
}

const path = "/strategies/registry";

export default function Strategies() {
  const [rows, setRows] = useState<Entry[]>([]);
  const [filter, setFilter] = useState("");
  const [market, setMarket] = useState("");
  const [actor, setActor] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function refresh() {
    setRows(await getJson<Entry[]>(path));
  }
  useEffect(() => { refresh().catch(e => setMessage(String(e))); }, []);
  async function submit(url: string, body: object) {
    setBusy(true);
    try {
      const result = await postJson<{ status?: string }>(path + url, body);
      setMessage(result.status === "proposed" ? "Change awaiting approval" : "Change saved");
      await refresh();
    } catch (e) { setMessage(String(e)); }
    finally { setBusy(false); }
  }
  return <>
    <section className="panel">
      <h2>Strategy registry</h2>
      <div className="panelActions">
        <select aria-label="Market" value={market} onChange={e => setMarket(e.target.value)}>
          <option value="">All markets</option>
          {Array.from(new Set(rows.map(r => r.market))).map(m => <option key={m}>{m}</option>)}
        </select>
        <select aria-label="Strategy" value={filter} onChange={e => setFilter(e.target.value)}>
          <option value="">All strategies</option>
          {rows.map(r => <option key={r.strategy_id}>{r.strategy_id}</option>)}
        </select>
        <input placeholder="Approver name" aria-label="Approver name" value={actor} onChange={e => setActor(e.target.value)} />
        <button className="tableButton" onClick={() => refresh().catch(e => setMessage(String(e)))}>Refresh</button>
      </div>
      <p role="status">{message}</p>
      {rows[0] && <p>Manual holdings &middot; {positions(rows[0].manual)}</p>}
      {!!rows[0]?.overrides.length && <p>Registry overrides {rows[0].overrides.join(", ")}</p>}
      <p className="panelNote">Reductions apply immediately. Promotions require a proven backtest and separate approval.</p>
    </section>
    {rows.filter(r => (!filter || r.strategy_id === filter) && (!market || r.market === market)).map(r =>
      <section className="panel" key={r.strategy_id + r.version}>
        <h2>{r.strategy_id} &middot; {r.mode}</h2>
        <p>{r.market} / {r.kind} / {r.schedule} / priority {r.priority} {r.auto_approve && " / paper auto-approval enabled"}</p>
        <p>Holdings &middot; {positions(r.sleeve)}</p>
        <p>Parameters &middot; {r.parameters || "Default"} / {r.universe.join(", ") || "Ranked universe"} {r.analysts.join(", ")}</p>
        {r.daily && <p>Latest review &middot; Orders {totals(r.daily.orders)} / Observations {totals(r.daily.observations)}</p>}
        {r.score ? <>
          <p>{r.score.validation_status} &middot; Return {r.score.return_pct?.toFixed(2)}%</p>
          {Object.entries(r.score.benchmarks).map(([name, value]) => <span key={name}>{name} {value == null ? "Unavailable" : value.toFixed(2) + "%"} &nbsp;</span>)}
          <p>{r.score.warnings.join(" / ")}</p>
        </> : <p>No backtest recorded</p>}
        <form onSubmit={event => {
          event.preventDefault();
          const fields = new FormData(event.currentTarget);
          const budget = Object.fromEntries(Object.keys(r.budget).map(k => [k, Number(fields.get(k))]));
          const id = String(fields.get("backtest_id")).trim();
          submit("/" + r.strategy_id + "/mode", { mode: fields.get("mode"), budget, version: r.version, ...(id && { backtest_id: id }) });
        }}>
          <div className="panelActions">
            {Object.entries(r.budget).map(([key, value]) =>
              <label key={key}>{key.replaceAll("_", " ")} <input type="number" name={key} required min="0" step={key === "max_positions" ? 1 : "any"} defaultValue={value} style={{width: 84}} /></label>)}
          </div>
          <div className="panelActions">
            <select name="mode" aria-label="Mode" defaultValue={r.mode}>
              {["off","shadow","paper","live"].map(m => <option key={m}>{m}</option>)}
            </select>
            <input placeholder="Promotion backtest ID" name="backtest_id" />
            <button className="tableButton" disabled={busy}>Request change</button>
          </div>
        </form>
        {r.pending.map(p => <details key={p.id}>
          <summary>Pending change {p.id}</summary><pre>{JSON.stringify(p.proposed_parameters,null,2)}</pre>
          <button className="tableButton" disabled={busy || !actor.trim()} onClick={() => submit("/changes/" + p.id + "/approve", {approved_by: actor.trim()})}>Approve change</button>
        </details>)}
        <details><summary>Change history ({r.changes.length})</summary>
          {r.changes.slice().reverse().map(c => <details key={c.at}><summary>{c.at} / {c.actor}</summary><pre>{JSON.stringify(c,null,2)}</pre></details>)}
        </details>
      </section>)}
  </>;
}

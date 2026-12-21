"use client";

import { useState, useEffect } from "react";
import {
  CalendarClock,
  ShieldAlert,
  Activity,
  ClipboardCheck,
} from "lucide-react";
import { getJson, postJson, loadHaltStatus } from "../lib/api";

type Stats = {
  ic: number | null;
  stability: number | null;
  sessions: number;
  quintiles: Record<string, number>;
};
type Screen = {
  day: string;
  data: {
    slots: number;
    universe_size: number;
    selected: string[];
    candidates: {
      symbol: string;
      rank: number;
      score: number;
      selected: boolean;
      reason: string;
      signals: Record<string, number>;
      alpha?: number;
    }[];
  };
};
type Job = { at: string; name: string; status?: string };
type Overview = {
  level: string;
  approved_by: string | null;
  reason: string;
  changed_at: string;
  broker: string;
  day: string;
  active: string[];
  breakers: string[];
  trips: string[][];
  limits: Record<string, number | null>;
  used: number;
  jobs: Job[];
  next: Job[];
  waiting: Record<string, string[]>;
  automatic: {
    id: string;
    symbol: string;
    notional: number;
    submitted: boolean;
    checks: Record<string, unknown>;
  }[];
  held: { proposal_id: string; reason: string }[];
};
type Report = {
  day: string;
  data: {
    screen?: {
      overall: Stats;
      sources: Record<string, Stats>;
      replay: { status?: string };
    };
    settled: number;
    mined: { added: number };
    cases: {
      event?: string;
      reason?: string;
      loss?: number;
      explanation?: string;
    }[];
    decision?: { status?: string; comparison?: string };
    analysis_held?: string;
    credit: { mode: string; history_days: number; paper_streak: number };
    strategies: Record<
      string,
      {
        realized: number;
        slippage: number;
        tokens: number;
        hit_rate?: number | null;
      }
    >;
  };
};
const dollars = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
});
const label = (value: string) => value.replaceAll("_", " ");

function Jobs({ jobs, title }: { jobs: Job[]; title: string }) {
  return (
    <section className="panel">
      <h2>
        <CalendarClock />
        {title}
      </h2>
      <div className="loopScroll">
        <table>
          <thead>
            <tr>
              <th>ET</th>
              <th>Job</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            {jobs.map((job, i) => (
              <tr key={i}>
                <td>{job.at}</td>
                <td>{label(job.name)}</td>
                <td>{job.status || "Scheduled"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!jobs.length && <p className="panelNote">No jobs to show.</p>}
    </section>
  );
}

export default function Automation({
  refresh,
  stamp,
}: {
  refresh: () => Promise<void>;
  stamp: string;
}) {
  const [screen, setScreen] = useState<Screen | null>();
  const [date, setDate] = useState("");
  const [info, setInfo] = useState<Overview>();
  const [report, setReport] = useState<Report | null>();
  const [halt, setHalt] = useState<boolean>();
  const [error, setError] = useState("");
  const [halting, setHalting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [revision, reload] = useState(0);
  useEffect(() => {
    let live = true;
    const fail = (err: unknown) => {
      if (live) setError(String(err));
    };
    setScreen(undefined);
    getJson<Screen | null>("/discovery/lists/" + (date || "latest"))
      .then((v) => {
        if (live) setScreen(v);
      })
      .catch(() => {
        if (live) setScreen(null);
      });
    getJson<Overview>("/automation/overview")
      .then((v) => {
        if (live) setInfo(v);
      })
      .catch(fail);
    loadHaltStatus()
      .then((v) => {
        if (live) setHalt(v.halted);
      })
      .catch((e) => {
        if (live) setHalt(undefined);
        fail(e);
      });
    getJson<Report | null>("/reports/retrospective")
      .then((v) => {
        if (live) setReport(v);
      })
      .catch(fail);
    return () => {
      live = false;
    };
  }, [stamp, revision, date]);
  async function change(path: string, body: unknown) {
    const pending = path === "/live/halt" ? setHalting : setBusy;
    pending(true);
    setError("");
    try {
      await postJson(path, body);
      reload((v) => v + 1);
      void refresh();
    } catch (e) {
      setError(String(e));
    } finally {
      pending(false);
    }
  }
  function stop() {
    const reason = window.prompt(
      "Halt new buys and sells. Enter a reason to confirm.",
    );
    if (reason?.trim()) void change("/live/halt", { reason });
  }
  return (
    <div className="grid loop">
      <section className="panel">
        <h2>
          <Activity />
          Automation ·{" "}
          {halt === undefined
            ? "Halt status unknown"
            : halt
              ? "Trading halted"
              : "Trading enabled"}
          {info && (
            <span className="badge">
              {info.broker} / {info.level}
            </span>
          )}
          <button
            type="button"
            className="actionButton loopStop"
            disabled={halting}
            onClick={stop}
          >
            {halting ? "Halting…" : halt ? "Reassert halt" : "Halt trading"}
          </button>
        </h2>
        {error && (
          <p role="alert" className="panelNote errorText">
            {error}
          </p>
        )}
        {info && (
          <>
            <p className="panelNote">
              {info.reason} / {info.approved_by || "System"} /{" "}
              {new Date(info.changed_at).toLocaleString()}
            </p>
            <form
              key={info.changed_at}
              className="inlineForm"
              onSubmit={(e) => {
                e.preventDefault();
                const fields = new FormData(e.currentTarget);
                const level = String(fields.get("level")),
                  approved_by = String(fields.get("name")).trim() || null;
                if (
                  level === "auto" &&
                  !window.confirm(
                    "Enable automatic execution for eligible paper orders?",
                  )
                )
                  return;
                void change("/automation/level", {
                  level,
                  approved_by,
                  reason: fields.get("reason"),
                });
              }}
            >
              <select name="level" aria-label="Level" defaultValue={info.level}>
                <option value="manual">Manual</option>
                <option value="propose">Propose</option>
                <option value="auto" disabled={info.broker === "robinhood_mcp"}>
                  Auto
                </option>
              </select>
              <input
                name="name"
                aria-label="Approver"
                placeholder="Name for an increase"
              />
              <input
                name="reason"
                aria-label="Reason"
                required
                placeholder="Reason for change"
              />
              <button className="actionButton" disabled={busy}>
                Update level
              </button>
            </form>
          </>
        )}
      </section>
      {info && (
        <>
          <div className="grid two">
            <section className="panel">
              <h2>
                <ShieldAlert />
                Breakers
              </h2>
              <p className="panelNote">
                {info.active.length
                  ? "Blocking auto / " + info.active.map(label).join(", ")
                  : "No active blockers"}
              </p>
              <p className="panelNote">
                Trips today /{" "}
                {info.trips.flat().map(label).join(", ") || "None"}
              </p>
              <table>
                <tbody>
                  {Object.entries(info.limits).map(([key, v]) => (
                    <tr key={key}>
                      <td>{label(key)}</td>
                      <td>
                        {v == null
                          ? "Unset"
                          : key === "max_drawdown"
                            ? v * 100 + "%"
                            : key.includes("trades")
                              ? v
                              : dollars.format(v)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
            <section className="panel">
              <h2>
                <ClipboardCheck />
                Today / {info.day}
              </h2>
              <p className="loopAmount">{dollars.format(info.used)}</p>
              <p className="panelNote">
                Automatic notional reserved or submitted
              </p>
              {Object.entries(info.waiting).map(([key, ids]) => (
                <p key={key} className="panelNote">
                  {ids.length} {key} awaiting review
                </p>
              ))}
              {info.automatic.map((o) => (
                <details key={o.id}>
                  <summary>
                    {o.symbol} / {dollars.format(o.notional)} /{" "}
                    {o.submitted ? "Submitted" : "Reserved"}
                  </summary>
                  <pre>{JSON.stringify(o.checks, null, 2)}</pre>
                </details>
              ))}
              {info.held.map((v, i) => (
                <p key={i} className="panelNote">
                  {v.proposal_id} / {label(v.reason)}
                </p>
              ))}
            </section>
          </div>
          <div className="grid two">
            <Jobs title="Today's jobs" jobs={info.jobs} />
            <Jobs title="Next scheduled jobs" jobs={info.next} />
          </div>
        </>
      )}
      <section className="panel">
        <h2>Candidate discovery {screen?.day}</h2>
        <div className="inlineForm">
          <input
            type="date"
            value={date}
            aria-label="Discovery date"
            onChange={(e) => setDate(e.target.value)}
          />
          <button
            className="actionButton secondary"
            onClick={() => setDate("")}
          >
            Latest
          </button>
        </div>
        {screen ? (
          <>
            <p className="panelNote">
              {screen.data.selected.length} selected from{" "}
              {screen.data.universe_size} symbols / {screen.data.slots} slots
            </p>
            <div className="loopScroll">
              <table>
                <thead>
                  <tr>
                    <th>Rank</th>
                    <th>Symbol</th>
                    <th>Score</th>
                    <th>Decision</th>
                    <th>Signals</th>
                    <th>5-day vs SPY</th>
                  </tr>
                </thead>
                <tbody>
                  {screen.data.candidates.map((row) => (
                    <tr key={row.symbol}>
                      <td>{row.rank}</td>
                      <td>
                        <strong>{row.symbol}</strong>
                      </td>
                      <td>{row.score.toFixed(3)}</td>
                      <td>
                        {row.selected ? "Selected" : "Skipped"} / {row.reason}
                      </td>
                      <td>
                        {Object.entries(row.signals)
                          .map(
                            ([key, value]) =>
                              label(key) + " " + value.toFixed(3),
                          )
                          .join(" / ") || "No observations"}
                      </td>
                      <td>
                        {row.alpha == null
                          ? "Pending"
                          : (100 * row.alpha).toFixed(2) + "%"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <p className="panelNote">
            {screen === null
              ? "No list available for this session."
              : "Loading screen..."}
          </p>
        )}
      </section>
      <section className="panel">
        <h2>Weekly retrospective {report?.day}</h2>
        {!report ? (
          <p className="panelNote">No report available.</p>
        ) : (
          <>
            <p className="panelNote">
              {report.data.settled} settled / {report.data.mined.added} golden
              candidates /{" "}
              {report.data.decision?.status ||
                report.data.analysis_held ||
                "No change"}{" "}
              {report.data.decision?.comparison}
            </p>
            <p className="panelNote">
              Credit / {report.data.credit.mode} /{" "}
              {report.data.credit.history_days} days of history /{" "}
              {report.data.credit.paper_streak} passing drill days
            </p>
            {Object.entries(report.data.strategies).map(([id, row]) => (
              <p className="panelNote" key={id}>
                {id} / {dollars.format(row.realized)} realized /{" "}
                {dollars.format(row.slippage)} slippage / {row.tokens} tokens
              </p>
            ))}
            {report.data.screen && (
              <>
                <p className="panelNote">
                  Screen performance over twelve weeks / Weight replay{" "}
                  {report.data.screen.replay.status || "awaiting data"}
                </p>
                <div className="loopScroll">
                  <table>
                    <thead>
                      <tr>
                        <th>Signal</th>
                        <th>Sessions</th>
                        <th>Rank IC</th>
                        <th>Stability</th>
                        <th>Excess returns by quintile</th>
                      </tr>
                    </thead>
                    <tbody>
                      {Object.entries({
                        overall: report.data.screen.overall,
                        ...report.data.screen.sources,
                      }).map(([name, stat]) => (
                        <tr key={name}>
                          <td>{name}</td>
                          <td>{stat.sessions}</td>
                          <td>{stat.ic?.toFixed(3) ?? "-"}</td>
                          <td>{stat.stability?.toFixed(3) ?? "-"}</td>
                          <td>
                            {Object.entries(stat.quintiles)
                              .map(
                                ([q, v]) =>
                                  "Q" + q + " " + (v * 100).toFixed(2) + "%",
                              )
                              .join(" / ") || "-"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </>
            )}
            {report.data.cases.map((c, i) => (
              <p className="panelNote" key={i}>
                {c.event || "Loss"} / {c.reason ?? c.loss} {c.explanation}
              </p>
            ))}
          </>
        )}
      </section>
    </div>
  );
}

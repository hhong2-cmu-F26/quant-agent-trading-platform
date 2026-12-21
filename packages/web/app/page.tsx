"use client";

import Strategies from "./Strategies";

import {
  Activity,
  AlertTriangle,
  BarChart3,
  Bot,
  Ban,
  ClipboardCheck,
  FlaskConical,
  Stethoscope,
  Eye,
  FileText,
  LineChart,
  ListChecks,
  MessageSquare,
  Search,
  RefreshCw,
  RefreshCcw,
  ShieldCheck,
  TerminalSquare,
  WalletCards,
  XCircle
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  CAUSE_CATEGORIES,
  askDesk,
  listDeskQuestions,
  loadDeskQuestion,
  type DeskQuestion,
  askTriage,
  diagnoseIncident,
  loadIncident,
  loadTriageData,
  resolveIncident,
  reviewTriageCase,
  type Incident,
  compareEvals,
  loadEvalData,
  mineGoldenCases,
  reviewGoldenCase,
  type ChangeApproval,
  type EvalComparison,
  type EvalSummary,
  type GoldenCase,
  declineStaleApprovals,
  declineTradeApproval,
  loadBrokerData,
  placeBrokerExits,
  refreshRealizedResults,
  syncBrokerExits,
  type BrokerData,
  loadDashboardData,
  loadHaltStatus,
  loadWorkerLiveness,
  type WorkerLiveness,
  approveOrderProposal,
  cancelOrderProposal,
  createParameterSnapshot,
  fetchBrokerQuotes,
  fetchBrokerTradability,
  generateDailyReview,
  proposeFromResearch,
  researchReportUrl,
  queueAgentTask,
  approveParameterChange,
  proposeParameterChange,
  rejectParameterChange,
  reviewProtection,
  runBrokerReview,
  runLiveSafetyCheck,
  runPolicyReview,
  runRiskReview,
  runWorkerOnce,
  submitOrderProposal,
  syncBrokerOrders,
  syncPortfolio,
  type BrokerOrderSyncResult,
  type DashboardSummary,
  type EquityQuote,
  type EquityTradability,
  type LiveSafetyReport,
  type PortfolioSyncResult,
  type EvidenceGate,
  type EvidenceItem,
  type ResearchRun,
  type WorkerRunSummary,
  getAgentCredit,
  approveCreditTier,
  getCreditLedger,
  type CreditBoard,
  type CreditEntry,
} from "../lib/api";

type DashboardData = Awaited<ReturnType<typeof loadDashboardData>>;

import Automation from "./Automation";

const tabs = ["Operations", "Strategies", "Automation", "Orders", "Broker", "AI Desk", "Ask", "Evals", "Credit", "Triage", "Research", "Audit"] as const;
type Tab = (typeof tabs)[number];

export default function DashboardPage() {
  const [data, setData] = useState<DashboardData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<Tab>("Operations");
  const [updatedAt, setUpdatedAt] = useState<string>("");
  const [workerRun, setWorkerRun] = useState<WorkerRunSummary | null>(null);
  const [workerRunning, setWorkerRunning] = useState(false);
  const [portfolioSync, setPortfolioSync] = useState<PortfolioSyncResult | null>(null);
  const [syncRunning, setSyncRunning] = useState(false);
  const [orderSync, setOrderSync] = useState<BrokerOrderSyncResult | null>(null);
  const [orderSyncRunning, setOrderSyncRunning] = useState(false);
  const [safetyReport, setSafetyReport] = useState<LiveSafetyReport | null>(null);
  const [safetyRunning, setSafetyRunning] = useState(false);
  const [dailyReviewRunning, setDailyReviewRunning] = useState(false);
  const [protectingProposalId, setProtectingProposalId] = useState<string | null>(null);
  const [reviewingProposalId, setReviewingProposalId] = useState<string | null>(null);
  const [submittingProposalId, setSubmittingProposalId] = useState<string | null>(null);
  const [cancellingProposalId, setCancellingProposalId] = useState<string | null>(null);

  const livenessRequest = useRef(0);
  const [liveness, setLiveness] = useState<WorkerLiveness | null>(null);
  const [haltFlags, setHaltFlags] = useState<string[] | null>(null);

  async function refresh() {
    const requestId = ++livenessRequest.current;
    void loadWorkerLiveness().catch(() => null).then(status => {
      if (requestId === livenessRequest.current) setLiveness(status);
    });
    setLoading(true);
    setError(null);
    try {
      const nextData = await loadDashboardData();
      setData(nextData);
      setSafetyReport(nextData.safety);
      setUpdatedAt(new Date().toLocaleTimeString());
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to load dashboard");
    } finally {
      loadHaltStatus().then(state => setHaltFlags(state.flags)).catch(() => setHaltFlags(null));
      setLoading(false);
    }
  }

  useEffect(() => {
    refresh();
    const timer = window.setInterval(refresh, 15000);
    return () => window.clearInterval(timer);
  }, []);

  const summary = data?.summary;
  const riskState = useMemo(() => riskLabel(summary), [summary]);

  async function runWorker() {
    setWorkerRunning(true);
    setError(null);
    try {
      const summary = await runWorkerOnce(10);
      setWorkerRun(summary);
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to run worker");
    } finally {
      setWorkerRunning(false);
    }
  }

  async function runPortfolioSync() {
    setSyncRunning(true);
    setError(null);
    try {
      const result = await syncPortfolio();
      setPortfolioSync(result);
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to sync portfolio");
    } finally {
      setSyncRunning(false);
    }
  }

  async function runOrderSync() {
    setOrderSyncRunning(true);
    setError(null);
    try {
      const result = await syncBrokerOrders(50);
      setOrderSync(result);
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to sync broker orders");
    } finally {
      setOrderSyncRunning(false);
    }
  }

  async function runSafetyCheck() {
    setSafetyRunning(true);
    setError(null);
    try {
      const result = await runLiveSafetyCheck();
      setSafetyReport(result);
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to run safety check");
    } finally {
      setSafetyRunning(false);
    }
  }

  async function cancelProposal(proposalId: string) {
    setCancellingProposalId(proposalId);
    setError(null);
    try {
      await cancelOrderProposal(proposalId);
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to cancel order");
    } finally {
      setCancellingProposalId(null);
    }
  }

  async function runProtectionReview(proposalId: string) {
    setProtectingProposalId(proposalId);
    setError(null);
    try {
      await reviewProtection(proposalId);
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to review protection");
    } finally {
      setProtectingProposalId(null);
    }
  }

  async function runOrderAction(proposalId: string, action: "risk" | "broker" | "policy" | "approve" | "submit") {
    const setBusy = action === "submit" ? setSubmittingProposalId : setReviewingProposalId;
    setBusy(proposalId);
    setError(null);
    try {
      if (action === "risk") await runRiskReview(proposalId);
      if (action === "broker") await runBrokerReview(proposalId);
      if (action === "policy") await runPolicyReview(proposalId);
      if (action === "approve") await approveOrderProposal(proposalId);
      if (action === "submit") await submitOrderProposal(proposalId);
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to update order");
    } finally {
      setBusy(null);
    }
  }

  async function runDailyReview() {
    setDailyReviewRunning(true);
    setError(null);
    try {
      await generateDailyReview();
      await refresh();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "Unable to generate daily review");
    } finally {
      setDailyReviewRunning(false);
    }
  }

  return (
    <main>
      <header className="shell header">
        <div>
          <p className="eyebrow">Agentic Quant Trading</p>
          <h1>Command Center</h1>
        </div>
        <div className="headerActions">
          <span className="statusText">{updatedAt ? `Updated ${updatedAt}` : "Waiting for API"}</span>
          <button className="iconButton" onClick={refresh} aria-label="Refresh dashboard" title="Refresh dashboard">
            <RefreshCcw size={18} />
          </button>
        </div>
      </header>

      {liveness?.cycles_blocked ? (
        <div className="shell errorText" role="alert">
          <strong>{liveness.state === "stale" ? "Worker heartbeat stale." : liveness.state === "never_seen" ? "No worker heartbeat recorded." : "Worker restarting."}</strong>{" "}
          Research cycles are paused.
          {liveness.heartbeat_at && ` Last heartbeat ${new Date(liveness.heartbeat_at).toLocaleString()}.` }
          {liveness.reconciliation_required && " Order reconciliation is required."}
          {liveness.recovery_error && " Reconciliation failed. Check the worker log."}
        </div>
      ) : (
        <p className="shell" role="status">
          {!liveness ? "Worker status unavailable" : liveness.state === "never_seen" ? "No worker heartbeat recorded" : "Worker heartbeat current"}
        </p>
      )}

      {haltFlags === null ? (
        <p className="shell" role="status">Trading halt status unavailable</p>
      ) : haltFlags.length > 0 && (
        <div className="shell errorText" role="alert">
          <strong>Trading halted ({haltFlags.join(", ")}).</strong> New buys and sells are blocked. Protective orders remain enabled.
        </div>
      )}

      <section className="shell statusBand" aria-label="Platform status">
        <Metric icon={<WalletCards />} label="Equity" value={money(summary?.account?.equity)} detail={`Cash ${money(summary?.account?.cash)}`} />
        <Metric icon={<ShieldCheck />} label="Buying Power" value={money(summary?.account?.buying_power)} detail={riskState} tone={riskState === "Constrained" ? "warn" : "ok"} />
        <Metric icon={<Bot />} label="Agents" value={summary?.agent_count ?? 0} detail={`${summary?.pending_task_count ?? 0} pending tasks`} />
        <Metric icon={<ListChecks />} label="Orders" value={summary?.proposal_count ?? 0} detail={`${summary?.open_position_count ?? 0} open positions`} />
        <Metric icon={<BarChart3 />} label="Backtests" value={summary?.backtest_count ?? 0} detail={`${data?.scores.length ?? 0} scored`} />
        <Metric icon={<Eye />} label="Observations" value={summary?.observation_count ?? 0} detail={`${data?.observations.length ?? 0} visible`} />
        <Metric icon={<ShieldCheck />} label="Safety" value={safetyReport?.passed ? "Pass" : "Review"} detail={`${safetyReport?.issue_count ?? 0} issues`} tone={safetyReport?.passed ? "ok" : "warn"} />
      </section>

      {data?.capabilities && (
        <div className="shell">
          <strong>{data.capabilities.broker} adapter support</strong>{" "}
          {[data.capabilities.reads && "reads", data.capabilities.paper && "paper", data.capabilities.live && "live"].filter(Boolean).join(", ")}
          {" | "}{Object.entries(data.capabilities.support).map(([key, yes]) => key + (yes ? " supported" : " unavailable")).join(", ")}
        </div>
      )}
      <section className="shell toolbar">
        <div className="tabs" role="tablist" aria-label="Dashboard sections">
          {tabs.map((tab) => (
            <button key={tab} className={tab === activeTab ? "tab active" : "tab"} onClick={() => setActiveTab(tab)} type="button">
              {tab}
            </button>
          ))}
        </div>
        {loading && <span className="statusText">Loading</span>}
        <button className="actionButton" onClick={runWorker} disabled={workerRunning} type="button">
          <TerminalSquare size={16} />
          {workerRunning ? "Running" : "Run Worker"}
        </button>
        <button className="actionButton secondary" onClick={runPortfolioSync} disabled={syncRunning} type="button">
          <RefreshCw size={16} />
          {syncRunning ? "Syncing" : "Sync Portfolio"}
        </button>
        <button className="actionButton secondary" onClick={runOrderSync} disabled={orderSyncRunning} type="button">
          <RefreshCw size={16} />
          {orderSyncRunning ? "Syncing" : "Sync Orders"}
        </button>
        <button className="actionButton secondary" onClick={runSafetyCheck} disabled={safetyRunning} type="button">
          <ShieldCheck size={16} />
          {safetyRunning ? "Checking" : "Safety Check"}
        </button>
        <button className="actionButton secondary" onClick={runDailyReview} disabled={dailyReviewRunning} type="button">
          <FileText size={16} />
          {dailyReviewRunning ? "Generating" : "Daily Review"}
        </button>
        {workerRun && (
          <span className="statusText">
            Worker {workerRun.processed} processed, {workerRun.failed} failed
          </span>
        )}
        {portfolioSync && (
          <span className="statusText">
            Portfolio {portfolioSync.position_count} positions
          </span>
        )}
        {orderSync && (
          <span className="statusText">
            Orders {orderSync.reconciled}/{orderSync.checked} reconciled
          </span>
        )}
        {error && (
          <span className="errorText">
            <AlertTriangle size={16} /> {error}
          </span>
        )}
      </section>

      {activeTab === "Automation" && <section className="shell workspace"><Automation refresh={refresh} stamp={updatedAt}/></section>}
      {data && activeTab !== "Automation" && (
        <section className="shell workspace">
          {activeTab === "Strategies" && <Strategies />}
          {activeTab === "Operations" && <Operations data={data} />}
          {activeTab === "Orders" && (
            <Orders
              data={data}
              onCancel={cancelProposal}
              onProtectionReview={runProtectionReview}
              onOrderAction={runOrderAction}
              cancellingProposalId={cancellingProposalId}
              protectingProposalId={protectingProposalId}
              reviewingProposalId={reviewingProposalId}
              submittingProposalId={submittingProposalId}
            />
          )}
          {activeTab === "Broker" && <Broker onError={setError} />}
          {activeTab === "AI Desk" && <AiDesk data={data} onRefresh={refresh} onError={setError} />}
          {activeTab === "Ask" && <Ask onError={setError} />}
          {activeTab === "Evals" && <Evals data={data} onError={setError} />}
          {activeTab === "Credit" && <Credit onError={setError} />}
          {activeTab === "Triage" && <Triage data={data} onError={setError} />}
          {activeTab === "Research" && <Research data={data} onRefresh={refresh} onError={setError} />}
          {activeTab === "Audit" && <Audit data={data} />}
        </section>
      )}
    </main>
  );
}

function Operations({ data }: { data: DashboardData }) {
  return (
    <div className="grid two">
      <Panel title="Live Safety" icon={<ShieldCheck />}>
        <table>
          <thead>
            <tr>
              <th>Severity</th>
              <th>Code</th>
              <th>Message</th>
            </tr>
          </thead>
          <tbody>
            {data.safety.issues.length === 0 ? (
              <tr>
                <td><Badge value="pass" /></td>
                <td>live_safety</td>
                <td>No active safety issues</td>
              </tr>
            ) : (
              data.safety.issues.map((issue, index) => (
                <tr key={`${index}-${issue.code}-${issue.message}`}>
                  <td><Badge value={issue.severity} /></td>
                  <td>{issue.code}</td>
                  <td>{issue.message}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </Panel>
      <Panel title="Agent Tasks" icon={<TerminalSquare />}>
        <table>
          <thead>
            <tr>
              <th>Kind</th>
              <th>Status</th>
              <th>Agent</th>
              <th>Completed</th>
            </tr>
          </thead>
          <tbody>
            {data.tasks.map((task) => (
              <tr key={task.id}>
                <td>{task.kind}</td>
                <td><Badge value={task.status} /></td>
                <td>{shortId(task.agent_id)}</td>
                <td>{time(task.completed_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Agents" icon={<Bot />}>
        <div className="list">
          {data.agents.map((agent) => (
            <article className="rowCard" key={agent.id}>
              <strong>{agent.name}</strong>
              <span>{agent.role}</span>
              <code>{shortId(agent.id)}</code>
            </article>
          ))}
        </div>
      </Panel>
      <Panel title="Daily Reviews" icon={<FileText />}>
        <table>
          <thead>
            <tr>
              <th>Date</th>
              <th>Equity</th>
              <th>Trades</th>
              <th>Realized</th>
              <th>LLM tokens</th>
              <th>LLM cost</th>
              <th>Anomalies</th>
              <th>Generated</th>
            </tr>
          </thead>
          <tbody>
            {data.dailyReports.length === 0 ? (
              <tr>
                <td>-</td>
                <td>$0</td>
                <td>0</td>
                <td>-</td>
                <td>-</td>
                <td>-</td>
                <td>0</td>
                <td>-</td>
              </tr>
            ) : (
              data.dailyReports.map((report) => (
                <tr key={report.id}>
                  <td>{report.report_date}
                    {report.risk_summary.context && (
                      <details>
                        <summary>Risk context</summary>
                        <div>Volatility shares {Object.entries(report.risk_summary.context.risk_contributions).map(([s, n]) => s + " " + (100 * n).toFixed(1) + "%").join(", ") || "unavailable"}</div>
                        <div>Watchlist correlations {report.risk_summary.context.correlation.converging == null ? "unavailable" : report.risk_summary.context.correlation.converging ? "converging" : "no convergence"}</div>
                        {report.risk_summary.context.drawdowns.map(d => <div key={d.peak}>Peak {d.peak}, trough {d.trough} ({(100 * d.depth).toFixed(1)}%), recovery {d.recovery ?? "pending"}, {d.duration_days} days</div>)}
                      </details>
                    )}
                  </td>
                  <td>{money(toNumber(report.account_summary.equity))}</td>
                  <td>{metric(report.trade_summary.filled_order_count)}</td>
                  <td>{dailyRealized(report.trade_summary.realized_pnl)}</td>
                  <td>{dailyCost(report.trade_summary.costs, "llm_tokens")}</td>
                  <td>{dailyCost(report.trade_summary.costs, "llm_cost_usd")}</td>
                  <td>{report.anomalies.length}</td>
                  <td>{time(report.generated_at)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </Panel>
    </div>
  );
}

function Orders({
  data,
  onCancel,
  onProtectionReview,
  onOrderAction,
  cancellingProposalId,
  protectingProposalId,
  reviewingProposalId,
  submittingProposalId
}: {
  data: DashboardData;
  onCancel: (proposalId: string) => void;
  onProtectionReview: (proposalId: string) => void;
  onOrderAction: (proposalId: string, action: "risk" | "broker" | "policy" | "approve" | "submit") => void;
  cancellingProposalId: string | null;
  protectingProposalId: string | null;
  reviewingProposalId: string | null;
  submittingProposalId: string | null;
}) {
  return (
    <div className="grid two">
      <Panel title="Order Proposals" icon={<ClipboardCheck />}>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Side</th>
              <th>Qty</th>
              <th>Status</th>
              <th>Risk</th>
              <th>Protection</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {data.proposals.map((proposal) => (
              <tr key={proposal.id}>
                <td>{proposal.symbol}<small> {proposal.strategy_id || "manual"}</small>
                  {!!proposal.cross_strategies?.length && <strong> Opposes {proposal.cross_strategies.join(", ")}</strong>}
                </td>
                <td>{proposal.side}</td>
                <td>{number(proposal.quantity)}</td>
                <td><Badge value={proposal.status} /></td>
                <td>{proposal.risk ? (proposal.risk.approved ? "approved" : "blocked") : "pending"}</td>
                <td>{proposal.protection ? (proposal.protection.approved ? "approved" : "blocked") : "pending"}</td>
                <td>
                  <OrderActions
                    proposal={proposal}
                    busy={reviewingProposalId === proposal.id || protectingProposalId === proposal.id || submittingProposalId === proposal.id || cancellingProposalId === proposal.id}
                    onCancel={onCancel}
                    onProtectionReview={onProtectionReview}
                    onOrderAction={onOrderAction}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Broker Orders" icon={<Activity />}>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Status</th>
              <th>Filled</th>
              <th>Avg Fill</th>
            </tr>
          </thead>
          <tbody>
            {data.brokerOrders.map((order) => (
              <tr key={order.broker_order_id}>
                <td>{order.symbol}</td>
                <td><Badge value={order.status} /></td>
                <td>{number(order.filled_quantity)} / {number(order.submitted_quantity)}</td>
                <td>{money(order.average_fill_price)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
    </div>
  );
}

function OrderActions({
  proposal,
  busy,
  onCancel,
  onProtectionReview,
  onOrderAction
}: {
  proposal: DashboardData["proposals"][number];
  busy: boolean;
  onCancel: (proposalId: string) => void;
  onProtectionReview: (proposalId: string) => void;
  onOrderAction: (proposalId: string, action: "risk" | "broker" | "policy" | "approve" | "submit") => void;
}) {
  if (proposal.status === "proposed") {
    return (
      <button className="tableButton neutral" onClick={() => onOrderAction(proposal.id, "risk")} disabled={busy} type="button">
        <ShieldCheck size={14} />
        Risk
      </button>
    );
  }
  if (!proposal.protection && ["risk_approved", "broker_reviewed", "approved_for_execution"].includes(proposal.status)) {
    return (
      <button className="tableButton neutral" onClick={() => onProtectionReview(proposal.id)} disabled={busy} type="button">
        <ShieldCheck size={14} />
        Protect
      </button>
    );
  }
  if (proposal.status === "risk_approved") {
    return (
      <button className="tableButton neutral" onClick={() => onOrderAction(proposal.id, "broker")} disabled={busy} type="button">
        <ClipboardCheck size={14} />
        Broker
      </button>
    );
  }
  if (proposal.status === "broker_reviewed") {
    return (
      <button className="tableButton neutral" onClick={() => onOrderAction(proposal.id, "approve")} disabled={busy} type="button">
        <ClipboardCheck size={14} />
        Approve
      </button>
    );
  }
  if (proposal.status === "approved_for_execution" && proposal.execution_policy?.checks?.paper_automatic) {
    if (proposal.dispatch_reserved_at) return <span>Check reconciliation</span>;
    return <button className="tableButton neutral" disabled={busy} onClick={() => onOrderAction(proposal.id, "approve")}>Take over manually</button>;
  }
  if (proposal.status === "approved_for_execution") {
    return (
      <button className="tableButton neutral" onClick={() => onOrderAction(proposal.id, "submit")} disabled={busy} type="button">
        <TerminalSquare size={14} />
        Submit
      </button>
    );
  }
  if (proposal.status === "submitted") {
    return (
      <button className="tableButton" onClick={() => onCancel(proposal.id)} disabled={busy} type="button">
        <Ban size={14} />
        Cancel
      </button>
    );
  }
  return <span className="statusText">-</span>;
}

function Research({ data, onRefresh, onError }: { data: DashboardData; onRefresh: () => Promise<void>; onError: (message: string | null) => void }) {
  const [symbolsText, setSymbolsText] = useState("AAPL,MSFT");
  const [quotes, setQuotes] = useState<EquityQuote[]>([]);
  const [tradability, setTradability] = useState<EquityTradability[]>([]);
  const [checking, setChecking] = useState(false);
  const [strategyId, setStrategyId] = useState("long_momentum_v1");
  const [minMomentum, setMinMomentum] = useState("0.03");
  const [maxVolatility, setMaxVolatility] = useState("0.6");
  const [targetNotional, setTargetNotional] = useState("500");
  const [parameterRationale, setParameterRationale] = useState("");
  const [parameterBusy, setParameterBusy] = useState<string | null>(null);

  async function checkBrokerSymbols() {
    const symbols = symbolsText.split(",").map((symbol) => symbol.trim()).filter(Boolean);
    if (!symbols.length) return;
    setChecking(true);
    try {
      const [quoteResult, tradabilityResult] = await Promise.all([
        fetchBrokerQuotes(symbols),
        fetchBrokerTradability(symbols)
      ]);
      setQuotes(quoteResult.quotes);
      setTradability(tradabilityResult.tradability);
    } finally {
      setChecking(false);
    }
  }

  function parameterPayload() {
    return {
      min_momentum: Number(minMomentum),
      max_volatility: Number(maxVolatility),
      target_notional: Number(targetNotional)
    };
  }

  async function createActiveSnapshot() {
    setParameterBusy("snapshot");
    onError(null);
    try {
      await createParameterSnapshot({
        strategy_id: strategyId,
        parameters: parameterPayload(),
        source: "operator_dashboard",
        active: true
      });
      await onRefresh();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to create parameter snapshot");
    } finally {
      setParameterBusy(null);
    }
  }

  async function proposeParameters() {
    setParameterBusy("propose");
    onError(null);
    try {
      await proposeParameterChange({
        strategy_id: strategyId,
        proposed_parameters: parameterPayload(),
        rationale: parameterRationale
      });
      setParameterRationale("");
      await onRefresh();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to propose parameter change");
    } finally {
      setParameterBusy(null);
    }
  }

  async function decideParameterChange(changeId: string, decision: "approve" | "reject") {
    setParameterBusy(changeId);
    onError(null);
    try {
      if (decision === "approve") {
        await approveParameterChange(changeId, "operator_dashboard");
      } else {
        await rejectParameterChange(changeId, "Rejected from dashboard", "operator_dashboard");
      }
      await onRefresh();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to update parameter change");
    } finally {
      setParameterBusy(null);
    }
  }

  return (
    <div className="grid two">
      <Panel title="Strategy Scores" icon={<LineChart />}>
        <table>
          <thead>
            <tr>
              <th>Rank</th>
              <th>Strategy</th>
              <th>Symbol</th>
              <th>Score</th>
              <th>Return</th>
              <th>Holdout</th>
              <th>Costs / turnover</th>
              <th>Validation</th>
              <th>Drawdown</th>
              <th title="Directional calls that beat the benchmark (research backtests)">Hit rate</th>
              <th title="Realized at the broker for this strategy (reported, not scored)">Realized</th>
            </tr>
          </thead>
          <tbody>
            {data.scores.map((score) => (
              <tr key={score.backtest_id}>
                <td>{score.rank ?? "Unranked"}</td>
                <td>{score.strategy_id}</td>
                <td>{score.symbol}</td>
                <td>{score.score?.toFixed(2) ?? "-"}</td>
                <td>{score.return_pct == null ? "-" : `${score.return_pct.toFixed(2)}%`}</td>
                <td>{score.out_of_sample_return_pct == null ? "-" : `${score.out_of_sample_return_pct.toFixed(2)}%`}</td>
                <td>
                  {score.total_cost == null ? "-" : money(score.total_cost)}
                  {score.turnover != null && <div>{(score.turnover * 100).toFixed(1)}% turnover</div>}
                  {score.dividends_included === false && <div>Excludes dividends</div>}
                  {Object.entries(score.benchmarks).map(([key, value]) => <div key={key}>{key} {value == null ? "unavailable" : value.toFixed(2) + "%"}</div>)}
                  {score.survivorship && <div>Survivorship {score.survivorship}</div>}
                </td>
                <td>
                  <details>
                    <summary>{score.validation_status}</summary>
                    <div>{score.validation.basis?.replaceAll("_", " ") ?? "No validation history"}</div>
                    <div>Permutation p {score.validation.permutation_p?.toFixed(3) ?? "unavailable"}</div>
                    <div>Sharpe 95% CI {score.validation.sharpe_95?.map(n => n.toFixed(2)).join(" to ") ?? "unavailable"}</div>
                    <div>Positive test periods {score.validation.walk_forward?.positive ?? 0}/{score.validation.walk_forward?.total ?? 0}</div>
                    {score.warnings.map(w => <div key={w}>{w}</div>)}
                  </details>
                </td>
                <td>{score.max_drawdown_pct == null ? "-" : `${score.max_drawdown_pct.toFixed(2)}%`}</td>
                <td>{score.directional_hit_rate == null ? "-" : `${(score.directional_hit_rate * 100).toFixed(0)}%`}</td>
                <td title={score.broker_trade_count == null ? "No broker results recorded" : `${score.broker_trade_count} trades, ${score.broker_win_rate == null ? "-" : (score.broker_win_rate * 100).toFixed(0) + "%"} won`}>
                  {score.broker_realized_gain == null ? "-" : money(score.broker_realized_gain)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Backtest Records" icon={<BarChart3 />}>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Strategy</th>
              <th>Trades</th>
              <th>Return</th>
              <th>Regime</th>
              <th>Created</th>
            </tr>
          </thead>
          <tbody>
            {data.backtests.map((record) => (
              <tr key={record.id}>
                <td>{record.symbol}</td>
                <td>{record.strategy_id}</td>
                <td>{record.metrics.trade_count == null ? "-" : metric(record.metrics.trade_count)}</td>
                <td>{record.metrics.return_pct == null ? "-" : `${metric(record.metrics.return_pct)}%`}</td>
                <td>{marketRegime(record.metrics.grouped_performance)}</td>
                <td>{time(record.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Observation Queue" icon={<Eye />}>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Strategy</th>
              <th>Trigger</th>
              <th>Risk</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            {data.observations.map((record) => (
              <tr key={record.id}>
                <td>{record.symbol}</td>
                <td>{record.strategy_id}</td>
                <td>{record.trigger_kind}</td>
                <td>{record.risk_level ?? "-"}</td>
                <td><Badge value={record.status} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Parameter Governance" icon={<ListChecks />}>
        <div className="inlineForm">
          <input value={strategyId} onChange={(event) => setStrategyId(event.target.value)} aria-label="Strategy id" />
          <input value={minMomentum} onChange={(event) => setMinMomentum(event.target.value)} aria-label="Minimum momentum" />
          <input value={maxVolatility} onChange={(event) => setMaxVolatility(event.target.value)} aria-label="Maximum volatility" />
          <input value={targetNotional} onChange={(event) => setTargetNotional(event.target.value)} aria-label="Target notional" />
        </div>
        <div className="inlineForm">
          <input value={parameterRationale} onChange={(event) => setParameterRationale(event.target.value)} aria-label="Parameter rationale" />
          <button className="actionButton secondary" onClick={createActiveSnapshot} disabled={parameterBusy !== null} type="button">
            <ListChecks size={16} />
            Snapshot
          </button>
          <button className="actionButton" onClick={proposeParameters} disabled={parameterBusy !== null} type="button">
            <ClipboardCheck size={16} />
            Propose
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Strategy</th>
              <th>Status</th>
              <th>Key Params</th>
              <th>Updated</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {data.parameterChanges.length === 0 && data.parameterSnapshots.length === 0 ? (
              <tr>
                <td>long_momentum_v1</td>
                <td>none</td>
                <td>-</td>
                <td>-</td>
                <td>-</td>
              </tr>
            ) : (
              [
                ...data.parameterChanges.map((change) => ({
                  id: change.id,
                  strategy: change.strategy_id,
                  status: change.status,
                  params: change.proposed_parameters,
                  updated: change.updated_at,
                  actionable: change.status === "proposed"
                })),
                ...data.parameterSnapshots.filter((snapshot) => snapshot.active).map((snapshot) => ({
                  id: snapshot.id,
                  strategy: snapshot.strategy_id,
                  status: "active",
                  params: snapshot.parameters,
                  updated: snapshot.created_at,
                  actionable: false
                }))
              ].map((item) => (
                <tr key={item.id}>
                  <td>{item.strategy}</td>
                  <td><Badge value={item.status} /></td>
                  <td>{parameterSummary(item.params)}</td>
                  <td>{time(item.updated)}</td>
                  <td>
                    {item.actionable ? (
                      <span className="buttonGroup">
                        <button className="tableButton neutral" onClick={() => decideParameterChange(item.id, "approve")} disabled={parameterBusy !== null} type="button">
                          Approve
                        </button>
                        <button className="tableButton" onClick={() => decideParameterChange(item.id, "reject")} disabled={parameterBusy !== null} type="button">
                          Reject
                        </button>
                      </span>
                    ) : (
                      <span className="statusText">-</span>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </Panel>
      <Panel title="Broker Symbol Check" icon={<Search />}>
        <div className="inlineForm">
          <input value={symbolsText} onChange={(event) => setSymbolsText(event.target.value)} aria-label="Symbols" />
          <button className="actionButton" onClick={checkBrokerSymbols} disabled={checking} type="button">
            <Search size={16} />
            {checking ? "Checking" : "Check"}
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Bid</th>
              <th>Ask</th>
              <th>Last</th>
              <th>Tradability</th>
            </tr>
          </thead>
          <tbody>
            {quotes.map((quote) => {
              const state = tradability.find((item) => item.symbol === quote.symbol);
              return (
                <tr key={quote.symbol}>
                  <td>{quote.symbol}</td>
                  <td>{money(quote.bid_price)}</td>
                  <td>{money(quote.ask_price)}</td>
                  <td>{money(quote.last_trade_price)}</td>
                  <td><Badge value={state?.state ?? "unknown"} /></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </Panel>
    </div>
  );
}

function AiDesk({ data, onRefresh, onError }: { data: DashboardData; onRefresh: () => Promise<void>; onError: (message: string | null) => void }) {
  const [symbolsText, setSymbolsText] = useState("AAPL,MSFT");
  const [busy, setBusy] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const agent = data.agents[0];
  const selected = data.researchRuns.find((run) => run.id === selectedId) ?? data.researchRuns[0];
  const symbols = symbolsText.split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);

  async function act(label: string, action: () => Promise<unknown>) {
    setBusy(label);
    onError(null);
    try {
      await action();
      await onRefresh();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : `Unable to ${label}`);
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="grid two">
      <Panel title="Research Queue" icon={<Bot />}>
        <p className="hint">
          Agents research, debate and rate; the bridge sizes orders deterministically and every proposal still passes
          risk, protection, broker and policy review. Cycles never submit orders.
        </p>
        <div className="inlineForm">
          <input aria-label="Watchlist" value={symbolsText} onChange={(event) => setSymbolsText(event.target.value)} />
        </div>
        {!agent && <p className="hint">Register an agent first; queued tasks run as an agent.</p>}
        <div className="inlineForm">
          <button className="actionButton" type="button" disabled={!agent || !symbols.length || busy !== null}
            onClick={() => act("queue research", () => Promise.all(symbols.map((symbol) =>
              queueAgentTask(agent.id, "research.analyze", { symbol }))))}>
            {busy === "queue research" ? "Queueing..." : "Queue research"}
          </button>
          <button className="actionButton" type="button" disabled={!agent || !symbols.length || busy !== null}
            onClick={() => act("queue cycle", () => queueAgentTask(agent.id, "pipeline.run_cycle", { watchlist: symbols }))}>
            {busy === "queue cycle" ? "Queueing..." : "Queue full cycle"}
          </button>
          <button className="actionButton secondary" type="button" disabled={!agent || busy !== null}
            onClick={() => act("settle", () => queueAgentTask(agent.id, "research.settle_decisions", {}))}>
            Settle decisions
          </button>
        </div>
      </Panel>
      <Panel title="Research Runs" icon={<Search />}>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Date</th>
              <th>Status</th>
              <th>Rating</th>
              <th>Evidence</th>
              <th>Bridge</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {data.researchRuns.map((run) => (
              <tr key={run.id} className={run.id === selected?.id ? "selected" : ""} onClick={() => setSelectedId(run.id)}>
                <td>{run.symbol}</td>
                <td>{run.trade_date}</td>
                <td><Badge value={run.status} /></td>
                <td>{run.rating ?? "-"}</td>
                <td>{run.evidence_gate ? <Badge value={gateLabel(run.evidence_gate)} /> : "-"}</td>
                <td>{run.proposal_id ? shortId(run.proposal_id) : run.bridge_outcome ?? "-"}</td>
                <td>
                  {run.status === "completed" && !run.proposal_id && !run.bridge_outcome && (
                    <button className="actionButton secondary" type="button" disabled={busy !== null} onClick={(event) => {
                      event.stopPropagation();
                      act("propose", () => proposeFromResearch(run.id));
                    }}>Propose</button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      {selected && <ResearchDetail run={selected} />}
      <Panel title="Decision Outcomes" icon={<LineChart />}>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Date</th>
              <th>Rating</th>
              <th>Return</th>
              <th>Alpha</th>
              <th>Lesson</th>
            </tr>
          </thead>
          <tbody>
            {data.outcomes.map((outcome) => (
              <tr key={outcome.research_run_id}>
                <td>{outcome.symbol}</td>
                <td>{outcome.trade_date}</td>
                <td>{outcome.rating}</td>
                <td>{(outcome.raw_return * 100).toFixed(1)}%</td>
                <td>{(outcome.alpha_return * 100).toFixed(1)}% vs {outcome.benchmark}</td>
                <td>{outcome.reflection}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
    </div>
  );
}

function Ask({ onError }: { onError: (message: string | null) => void }) {
  const [questions, setQuestions] = useState<DeskQuestion[]>([]);
  const [selected, setSelected] = useState<DeskQuestion | null>(null);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);

  async function load() {
    try {
      setQuestions(await listDeskQuestions());
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to load questions");
    }
  }

  useEffect(() => {
    load();
  }, []);

  async function ask() {
    setBusy(true);
    onError(null);
    try {
      const answered = await askDesk(question.trim());
      setQuestion("");
      setSelected(answered);
      await load();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to ask the desk");
    } finally {
      setBusy(false);
    }
  }

  async function show(id: string) {
    try {
      setSelected(await loadDeskQuestion(id));
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to load the answer");
    }
  }

  const answer = selected?.answer;
  return (
    <div className="grid two">
      <Panel title="Ask the Desk" icon={<MessageSquare />}>
        <p className="hint">
          Ask why the platform did something. The desk answers from stored research runs, proposals, broker orders,
          outcomes and the audit log, citing what it read. It only reads.
        </p>
        <div className="inlineForm">
          <input aria-label="Question" placeholder="Why did we buy NVDA on the 3rd?" value={question}
            onChange={(event) => setQuestion(event.target.value)}
            onKeyDown={(event) => { if (event.key === "Enter" && question.trim() && !busy) ask(); }} />
          <button className="actionButton" type="button" disabled={!question.trim() || busy} onClick={ask}>
            {busy ? "Answering..." : "Ask"}
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Question</th>
              <th>Asked</th>
              <th>Check</th>
            </tr>
          </thead>
          <tbody>
            {questions.map((q) => (
              <tr key={q.id} className={q.id === selected?.id ? "selected" : ""} onClick={() => show(q.id)}>
                <td>{q.question}</td>
                <td>{time(q.created_at)}</td>
                <td>{q.error ? <Badge value="failed" /> : q.evidence_gate ? <Badge value={q.evidence_gate.passed ? "checked" : "unsupported"} /> : "-"}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {questions.length === 0 && <p className="hint">No questions yet.</p>}
      </Panel>
      {selected && (
        <Panel title="Answer" icon={<FileText />}>
          <p><strong>{selected.question}</strong></p>
          {selected.error && <p className="errorText">{selected.error}</p>}
          {answer && (
            <>
              <p><Badge value={`${answer.confidence} confidence`} /></p>
              <p>{answer.answer}</p>
              {selected.evidence_gate && (
                <EvidenceCheck gate={selected.evidence_gate} evidence={selected.evidence ?? []}
                  failedNote=" Treat this answer as unsupported." failedLabel="unsupported" />
              )}
            </>
          )}
        </Panel>
      )}
    </div>
  );
}

type TriageData = Awaited<ReturnType<typeof loadTriageData>>;

function Triage({ data, onError }: { data: DashboardData; onError: (message: string | null) => void }) {
  const [triage, setTriage] = useState<TriageData | null>(null);
  const [selected, setSelected] = useState<Incident | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [question, setQuestion] = useState("");
  const [category, setCategory] = useState<string>(CAUSE_CATEGORIES[0]);
  const [cause, setCause] = useState("");
  // The 30-second poll runs the first render's load(); the ref lets it reload
  // the incident selected now rather than jumping back to the first one.
  const selectedId = useRef<string | null>(null);
  const agent = data.agents[0];

  function select(incident: Incident | null) {
    selectedId.current = incident?.id ?? null;
    setSelected(incident);
  }

  async function load(keepId?: string) {
    try {
      const next = await loadTriageData();
      setTriage(next);
      const id = keepId ?? selectedId.current ?? next.incidents[0]?.id;
      select(id ? await loadIncident(id) : null);
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to load incidents");
    }
  }

  useEffect(() => {
    load();
    const timer = window.setInterval(() => load(), 30000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    if (selected?.diagnosis?.cause_category) setCategory(selected.diagnosis.cause_category);
  }, [selected?.id]);

  async function act(label: string, action: () => Promise<unknown>, keepId?: string) {
    setBusy(label);
    onError(null);
    try {
      await action();
      await load(keepId);
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : `Unable to ${label}`);
    } finally {
      setBusy(null);
    }
  }

  const incidents = triage?.incidents ?? [];
  const cases = triage?.cases ?? [];
  const approved = cases.filter((c) => c.status === "approved").length;
  const diagnosis = selected?.diagnosis;

  return (
    <div className="grid two">
      <Panel title="Incidents" icon={<AlertTriangle />}>
        <p className="hint">
          Failed tasks, live-safety errors, reconciliation mismatches, broker rejections and unknown agent orders open
          an incident, and the triage agent diagnoses it from the platform's records. It only reads; you act.
        </p>
        <div className="inlineForm">
          <input aria-label="Ask triage" placeholder="Describe something that looks wrong" value={question}
            onChange={(event) => setQuestion(event.target.value)} />
          <button className="actionButton" type="button" disabled={!question.trim() || busy !== null}
            onClick={() => act("ask triage", async () => {
              const incident = await askTriage(question.trim(), "");
              setQuestion("");
              select(incident);
            })}>
            {busy === "ask triage" ? "Diagnosing..." : "Ask triage"}
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Incident</th>
              <th>Kind</th>
              <th>Seen</th>
              <th>Status</th>
              <th>Cause</th>
            </tr>
          </thead>
          <tbody>
            {incidents.map((incident) => (
              <tr key={incident.id} className={incident.id === selected?.id ? "selected" : ""}
                onClick={() => act("open incident", async () => select(await loadIncident(incident.id)), incident.id)}>
                <td>{incident.title}</td>
                <td>{incident.kind.replaceAll("_", " ")}</td>
                <td>{incident.occurrences}x, {time(incident.last_seen_at)}</td>
                <td><Badge value={incident.status} /></td>
                <td>{incident.confirmed_category ?? incident.diagnosis?.cause_category ?? "-"}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {incidents.length === 0 && <p className="hint">No incidents.</p>}
      </Panel>
      {selected && (
        <Panel title="Diagnosis" icon={<Stethoscope />}>
          <p><strong>{selected.title}</strong></p>
          {selected.diagnosis_error && <p className="errorText">{selected.diagnosis_error}</p>}
          {diagnosis ? (
            <>
              <p><Badge value={diagnosis.cause_category} /> <Badge value={`${diagnosis.confidence} confidence`} /></p>
              <p>{diagnosis.likely_cause}</p>
              <p><strong>Next step ({diagnosis.next_step_action.replaceAll("_", " ")}):</strong> {diagnosis.next_step}</p>
              {selected.evidence_gate && (
                <EvidenceCheck gate={selected.evidence_gate} evidence={selected.evidence ?? []}
                  failedNote=" Treat this diagnosis as unsupported." failedLabel="unsupported" />
              )}
            </>
          ) : (
            !selected.diagnosis_error && <p className="hint">Not diagnosed yet.</p>
          )}
          <div className="inlineForm">
            <button className="actionButton secondary" type="button" disabled={busy !== null}
              onClick={() => act("diagnose", () => diagnoseIncident(selected.id), selected.id)}>
              {busy === "diagnose" ? "Diagnosing..." : diagnosis ? "Diagnose again" : "Diagnose now"}
            </button>
          </div>
          {selected.status === "resolved" ? (
            <p className="hint">Resolved: {selected.confirmed_category} {selected.confirmed_cause ? `- ${selected.confirmed_cause}` : ""}</p>
          ) : (
            <div className="inlineForm">
              <select aria-label="Confirmed cause" value={category} onChange={(event) => setCategory(event.target.value)}>
                {CAUSE_CATEGORIES.map((value) => <option key={value} value={value}>{value.replaceAll("_", " ")}</option>)}
              </select>
              <input aria-label="Confirmed cause detail" placeholder="What it really was" value={cause}
                onChange={(event) => setCause(event.target.value)} />
              <button className="actionButton" type="button" disabled={busy !== null}
                onClick={() => act("resolve", async () => {
                  await resolveIncident(selected.id, category, cause);
                  setCause("");
                }, selected.id)}>
                Resolve
              </button>
            </div>
          )}
          {selected.evidence && selected.evidence.length > 0 && (
            <details>
              <summary>Evidence ({selected.evidence.length})</summary>
              {selected.evidence.map((item) => (
                <div key={item.id}>
                  <p><strong>{item.id}</strong> {item.tool}</p>
                  <pre className="prose">{item.text}</pre>
                </div>
              ))}
            </details>
          )}
        </Panel>
      )}
      <Panel title="Triage Cases" icon={<FlaskConical />}>
        <p className="hint">
          A resolved incident that was diagnosed becomes a candidate case. Approved cases replay the agent on the tool
          results it saw and score whether it names the confirmed cause.
        </p>
        <table>
          <thead>
            <tr>
              <th>Incident</th>
              <th>Confirmed</th>
              <th>Agent said</th>
              <th>Status</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {cases.map((c) => (
              <tr key={c.id}>
                <td>{c.title}</td>
                <td>{c.confirmed_category}</td>
                <td>{c.original_category ?? "-"}</td>
                <td><Badge value={c.status} /></td>
                <td>
                  {c.status !== "approved" && (
                    <button className="actionButton secondary" type="button" disabled={busy !== null}
                      onClick={() => act("approve triage case", () => reviewTriageCase(c.id, true))}>Approve</button>
                  )}
                  {c.status !== "rejected" && (
                    <button className="actionButton secondary" type="button" disabled={busy !== null}
                      onClick={() => act("reject triage case", () => reviewTriageCase(c.id, false))}>Reject</button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="inlineForm">
          <button className="actionButton" type="button" disabled={!agent || !approved || busy !== null}
            onClick={() => act("queue triage eval", () => queueAgentTask(agent.id, "triage.eval", {}))}>
            Evaluate triage agent
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Eval</th>
              <th>Status</th>
              <th>Cases</th>
              <th>Cause match</th>
              <th>Gate</th>
              <th>Tokens</th>
            </tr>
          </thead>
          <tbody>
            {(triage?.evals ?? []).map((run) => (
              <tr key={run.id}>
                <td title={run.id}>{run.label || shortId(run.id)}</td>
                <td><Badge value={run.status} /></td>
                <td>{run.metrics.completed_count ?? 0}/{run.metrics.case_count ?? run.case_ids.length}</td>
                <td>{percent(run.metrics.hit_rate)}</td>
                <td>{percent(run.metrics.gate_pass_rate)}</td>
                <td>{number(run.metrics.total_tokens)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
    </div>
  );
}

type EvalData = Awaited<ReturnType<typeof loadEvalData>>;

function pct(value: number | null | undefined) {
  return value === null || value === undefined ? "-" : `${Math.round(value * 100)}%`;
}

function Credit({ onError }: { onError: (message: string | null) => void }) {
  const [scope, setScope] = useState<"decisions" | "backtest">("decisions");
  const [board, setBoard] = useState<CreditBoard | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [entries, setEntries] = useState<CreditEntry[]>([]);

  async function load(which = scope) {
    try {
      setBoard(await getAgentCredit(which));
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to load agent credit");
    }
  }

  useEffect(() => {
    load(scope);
  }, [scope]);

  async function raise(key: string) {
    const name = window.prompt("Raising a tier raises risk. Your name, to record the approval:");
    if (!name?.trim()) return;
    try {
      const tier = board?.tiers?.[key]?.pending_tier;
      if (!tier) return;
      await approveCreditTier(key, name.trim(), tier);
      onError(null);
      await load();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to approve the tier");
    }
  }

  async function open(key: string) {
    setSelected(key);
    try {
      setEntries((await getCreditLedger(key)).entries);
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to load the ledger");
    }
  }

  return (
    <div className="grid two">
      <Panel title="Agent Credit" icon={<BarChart3 />}>
        <p className="hint">
          Each settled decision is scored against the alpha its window delivered, scaled by the stock&apos;s volatility,
          and a closed trade adds its result per unit of risk. Reliability is what the platform acts on: the
          average score, shrunk toward zero and weighted toward recent decisions. Mode: {board?.mode ?? "-"}.
        </p>
        <div className="inlineForm">
          <select aria-label="Credit scope" value={scope} onChange={(event) => setScope(event.target.value as typeof scope)}>
            <option value="decisions">Live and paper</option>
            <option value="backtest">Backtests</option>
          </select>
          <button className="actionButton secondary" type="button" onClick={() => load()}>
            <RefreshCw size={16} /> Refresh
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Role</th>
              <th>Model</th>
              <th>Decisions</th>
              <th>Balance</th>
              <th>Reliability (80%)</th>
              <th>Hit</th>
              <th>Hold</th>
              <th>Review</th>
              <th>Tier</th>
            </tr>
          </thead>
          <tbody>
            {(board?.agents ?? []).map((row) => (
              <tr key={row.key} onClick={() => open(row.key)} className={row.key === selected ? "selected" : undefined}>
                <td>{row.role.replace(/_/g, " ")}</td>
                <td>{row.model} v{row.prompt_version}</td>
                <td>{row.decisions}</td>
                <td>{row.balance}</td>
                <td>
                  {row.reliability.toFixed(3)} ({row.interval[0].toFixed(2)} to {row.interval[1].toFixed(2)})
                </td>
                <td>{pct(row.hit_rate)}</td>
                <td>{pct(row.hold_rate)}</td>
                <td>{pct(row.review_rate)}</td>
                <td>
                  <Badge value={row.tier} />
                  {board?.tiers?.[row.key] && board.tiers[row.key].tier !== row.tier && (
                    <span className="hint"> in force: {board.tiers[row.key].tier}</span>
                  )}
                  {board?.tiers?.[row.key]?.pending_tier && (
                    <button
                      className="actionButton secondary"
                      type="button"
                      onClick={(event) => {
                        event.stopPropagation();
                        raise(row.key);
                      }}
                    >
                      Approve {board.tiers[row.key].pending_tier}
                    </button>
                  )}
                </td>
              </tr>
            ))}
            {!board?.agents.length && (
              <tr><td colSpan={9}>No credit yet. Entries are posted when decisions settle after the close.</td></tr>
            )}
          </tbody>
        </table>
      </Panel>
      <Panel title="Ledger" icon={<FileText />}>
        {selected ? <p className="hint">{selected}</p> : <p className="hint">Pick an agent to see its entries.</p>}
        <table>
          <thead>
            <tr>
              <th>Settled</th>
              <th>Symbol</th>
              <th>Call</th>
              <th>Kind</th>
              <th>z / R</th>
              <th>Points</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((entry) => (
              <tr key={entry.id}>
                <td>{entry.resolution_date}</td>
                <td>{entry.symbol} {entry.trade_date}</td>
                <td>{entry.rating ?? "-"}</td>
                <td>{entry.kind}</td>
                <td>{entry.kind === "money" ? `R ${entry.r_multiple?.toFixed(2)}` : `z ${entry.z?.toFixed(2)}`}</td>
                <td>{entry.points > 0 ? `+${entry.points}` : entry.points}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
    </div>
  );
}

function Evals({ data, onError }: { data: DashboardData; onError: (message: string | null) => void }) {
  const [evalData, setEvalData] = useState<EvalData | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [caseFilter, setCaseFilter] = useState<GoldenCase["status"] | "all">("candidate");
  const [baseId, setBaseId] = useState("");
  const [candidateId, setCandidateId] = useState("");
  const [comparison, setComparison] = useState<EvalComparison | null>(null);
  const agent = data.agents[0];

  async function load() {
    try {
      setEvalData(await loadEvalData());
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to load evals");
    }
  }

  useEffect(() => {
    load();
  }, []);

  async function act(label: string, action: () => Promise<unknown>) {
    setBusy(label);
    onError(null);
    try {
      await action();
      await load();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : `Unable to ${label}`);
    } finally {
      setBusy(null);
    }
  }

  async function compare() {
    setBusy("compare");
    onError(null);
    try {
      setComparison(await compareEvals(baseId, candidateId));
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to compare evals");
    } finally {
      setBusy(null);
    }
  }

  const cases = (evalData?.cases ?? []).filter((c) => caseFilter === "all" || c.status === caseFilter);
  const approvedCount = (evalData?.cases ?? []).filter((c) => c.status === "approved").length;
  const evals = evalData?.evals ?? [];

  return (
    <div className="grid two">
      <Panel title="Golden Set" icon={<FlaskConical />}>
        <p className="hint">
          Cases come from settled decisions and realized broker trades: clear wins, clear losses and Holds that missed a
          move. Each keeps the bars, news and fundamentals the agents could see. Only approved cases are replayed.
        </p>
        <div className="inlineForm">
          <button className="actionButton" type="button" disabled={busy !== null}
            onClick={() => act("mine cases", () => mineGoldenCases())}>
            {busy === "mine cases" ? "Mining..." : "Mine candidates"}
          </button>
          <select aria-label="Case status" value={caseFilter} onChange={(event) => setCaseFilter(event.target.value as typeof caseFilter)}>
            <option value="candidate">Candidates</option>
            <option value="approved">Approved ({approvedCount})</option>
            <option value="rejected">Rejected</option>
            <option value="all">All</option>
          </select>
          <button className="actionButton secondary" type="button" disabled={busy !== null} onClick={() => act("refresh", load)}>
            <RefreshCw size={16} /> Refresh
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Date</th>
              <th>Kind</th>
              <th>Rating</th>
              <th>Outcome</th>
              <th>Inputs</th>
              <th>Status</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {cases.map((c) => (
              <tr key={c.id}>
                <td>{c.symbol}</td>
                <td>{c.trade_date}</td>
                <td>{c.selection.replace("_", " ")}</td>
                <td>{c.original_rating ?? "-"}</td>
                <td>{caseOutcome(c)}</td>
                <td>{c.input_summary.bar_count ?? 0} bars, {c.input_summary.news_count ?? 0} news</td>
                <td><Badge value={c.status} /></td>
                <td>
                  {c.status !== "approved" && (
                    <button className="actionButton secondary" type="button" disabled={busy !== null}
                      onClick={() => act("approve case", () => reviewGoldenCase(c.id, true))}>Approve</button>
                  )}
                  {c.status !== "rejected" && (
                    <button className="actionButton secondary" type="button" disabled={busy !== null}
                      onClick={() => {
                        const note = window.prompt(`Why reject ${c.symbol} ${c.trade_date}?`, "noisy outcome");
                        if (note !== null) act("reject case", () => reviewGoldenCase(c.id, false, note));
                      }}>Reject</button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Eval Runs" icon={<ListChecks />}>
        <p className="hint">
          A replay reads only each case's stored data, so the same set gives the same inputs every time.
        </p>
        {!agent && <p className="hint">Register an agent first; evals run as worker tasks.</p>}
        <div className="inlineForm">
          <button className="actionButton" type="button" disabled={!agent || !approvedCount || busy !== null}
            onClick={() => act("queue eval", () => queueAgentTask(agent.id, "research.eval", {}))}>
            {busy === "queue eval" ? "Queueing..." : "Evaluate active settings"}
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Eval</th>
              <th>Status</th>
              <th>Cases</th>
              <th>Hit rate</th>
              <th>Alpha</th>
              <th>Gate</th>
              <th>Tokens</th>
            </tr>
          </thead>
          <tbody>
            {evals.map((run) => (
              <tr key={run.id}>
                <td title={run.id}>{run.label || shortId(run.id)}</td>
                <td><Badge value={run.status} /></td>
                <td>{run.metrics.completed_count ?? 0}/{run.metrics.case_count ?? run.case_ids.length}</td>
                <td>{percent(run.metrics.hit_rate)}</td>
                <td>{percent(run.metrics.mean_directional_alpha)}</td>
                <td>{percent(run.metrics.gate_pass_rate)}</td>
                <td>{number(run.metrics.total_tokens)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="inlineForm">
          <select aria-label="Base eval" value={baseId} onChange={(event) => setBaseId(event.target.value)}>
            <option value="">Base eval</option>
            {evals.map((run) => <option key={run.id} value={run.id}>{run.label || shortId(run.id)}</option>)}
          </select>
          <select aria-label="Candidate eval" value={candidateId} onChange={(event) => setCandidateId(event.target.value)}>
            <option value="">Candidate eval</option>
            {evals.map((run) => <option key={run.id} value={run.id}>{run.label || shortId(run.id)}</option>)}
          </select>
          <button className="actionButton secondary" type="button" disabled={!baseId || !candidateId || busy !== null} onClick={compare}>
            Compare
          </button>
        </div>
      </Panel>
      <Panel title="Research Setting Changes" icon={<ClipboardCheck />}>
        <p className="hint">A research setting change can be approved only with a completed eval of its own parameters.</p>
        {(evalData?.changes ?? []).length === 0 && <p className="hint">No proposed research setting changes.</p>}
        {(evalData?.changes ?? []).map((change, index) => {
          const approval: ChangeApproval | undefined = evalData?.approvals[index];
          return (
            <div key={change.id} className="evalChange">
              <p><strong>{shortId(change.id)}</strong> {researchParameterSummary(change.proposed_parameters)}</p>
              <table>
                <thead>
                  <tr>
                    <th></th>
                    <th>Hit rate</th>
                    <th>Alpha</th>
                    <th>Gate</th>
                    <th>Tokens</th>
                  </tr>
                </thead>
                <tbody>
                  <EvalSummaryRow label="Active" summary={approval?.active_eval ?? null} />
                  <EvalSummaryRow label="This change" summary={approval?.change_eval ?? null} />
                </tbody>
              </table>
              {approval && !approval.ready_to_approve && <p className="hint">{approval.reason}</p>}
              <div className="inlineForm">
                <button className="actionButton" type="button" disabled={!agent || !approvedCount || busy !== null}
                  onClick={() => act("queue change eval", () => queueAgentTask(agent.id, "research.eval", { change_id: change.id }))}>
                  Evaluate change
                </button>
                <button className="actionButton secondary" type="button" disabled={!approval?.ready_to_approve || busy !== null}
                  onClick={() => act("approve change", () => approveParameterChange(change.id))}>
                  Approve
                </button>
                {approval?.comparison && (
                  <button className="actionButton secondary" type="button" disabled={busy !== null}
                    onClick={() => setComparison(approval.comparison)}>
                    Case by case
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </Panel>
      {comparison && <EvalCompare comparison={comparison} />}
    </div>
  );
}

function EvalSummaryRow({ label, summary }: { label: string; summary: EvalSummary | null }) {
  if (!summary) {
    return (
      <tr>
        <td>{label}</td>
        <td colSpan={4}>no completed eval</td>
      </tr>
    );
  }
  return (
    <tr>
      <td title={summary.eval_id}>{label}</td>
      <td>{percent(summary.hit_rate)}</td>
      <td>{percent(summary.mean_directional_alpha)}</td>
      <td>{percent(summary.gate_pass_rate)}</td>
      <td>{number(summary.total_tokens)}</td>
    </tr>
  );
}

function EvalCompare({ comparison }: { comparison: EvalComparison }) {
  const side = (value: EvalComparison["rows"][number]["base"]) =>
    value ? `${value.error ? "failed" : value.rating ?? "-"}${value.hit === null ? "" : value.hit ? " (hit)" : " (miss)"}` : "-";
  return (
    <Panel title="Case by Case" icon={<BarChart3 />}>
      <p className="hint">
        {comparison.base.label || shortId(comparison.base.eval_id)} vs {comparison.candidate.label || shortId(comparison.candidate.eval_id)}:
        {" "}{comparison.changed_count} of {comparison.rows.length} ratings changed; hit rate {signedPercent(comparison.delta.hit_rate)},
        gate pass rate {signedPercent(comparison.delta.gate_pass_rate)}.
      </p>
      <table>
        <thead>
          <tr>
            <th>Symbol</th>
            <th>Date</th>
            <th>Kind</th>
            <th>Outcome</th>
            <th>Base</th>
            <th>Candidate</th>
          </tr>
        </thead>
        <tbody>
          {comparison.rows.map((row) => (
            <tr key={row.case_id} className={row.changed ? "selected" : ""}>
              <td>{row.symbol}</td>
              <td>{row.trade_date}</td>
              <td>{row.selection.replace("_", " ")}</td>
              <td>{percent(row.outcome_return)}</td>
              <td>{side(row.base)}</td>
              <td>{side(row.candidate)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Panel>
  );
}

function caseOutcome(c: GoldenCase) {
  const alpha = c.outcome.alpha_return;
  const realized = c.outcome.realized_gain;
  const parts = [];
  if (typeof alpha === "number") parts.push(`${(alpha * 100).toFixed(1)}% alpha`);
  if (typeof realized === "number") parts.push(`${money(realized)} realized`);
  return parts.join(", ") || "-";
}

function percent(value?: number | null) {
  return typeof value === "number" ? `${(value * 100).toFixed(1)}%` : "-";
}

function signedPercent(value?: number | null) {
  return typeof value === "number" ? `${value >= 0 ? "+" : ""}${(value * 100).toFixed(1)} pts` : "n/a";
}

function ResearchDetail({ run }: { run: ResearchRun }) {
  const decision = run.portfolio_decision ?? {};
  const sections: [string, string][] = [
    ["Portfolio manager decision", run.final_decision],
    ["Trader proposal", run.trader_plan],
    ["Research plan", run.investment_plan],
    ...Object.entries(run.reports).map(([key, text]) => [key.replaceAll("_", " "), text] as [string, string]),
    ["Bull / bear debate", run.investment_debate],
    ["Risk debate", run.risk_debate],
    ["Lessons given to the run", run.past_context]
  ];
  return (
    <Panel title={`Decision: ${run.symbol} ${run.trade_date}`} icon={<FileText />}>
      <p>
        <strong>{run.rating ?? "No rating"}</strong>
        {typeof decision.executive_summary === "string" ? ` - ${decision.executive_summary}` : ""}
      </p>
      <p className="hint">
        {run.provider === "scripted" ? "Scripted model (no live LLM)" : `${run.provider}: ${run.deep_model} / ${run.quick_model}`}
        {run.duration_seconds != null ? ` | ${run.duration_seconds.toFixed(1)}s` : ""}
        {run.error ? ` | error: ${run.error}` : ""}
        {run.resumed_from_step != null ? ` | resumed from step ${run.resumed_from_step}` : ""}
        {" | "}
        <a href={researchReportUrl(run.id)} target="_blank" rel="noreferrer">Full report</a>
      </p>
      {run.selection && <p className="hint">Selection · {run.selection.reason} {Object.entries(run.selection.signals || {}).map(([k,v]) => " / "+k+" "+v.toFixed(3))}</p>}
      {run.analyst_plan && (
        <p className="hint">
          Analysts chosen by the planner: <strong>{run.analyst_plan.analysts.join(", ")}</strong>{" "}
          ({run.analyst_plan.max_tool_rounds} tool rounds; approved {run.analyst_plan.approved_analysts.join(", ")},{" "}
          {run.analyst_plan.approved_max_tool_rounds} rounds)
          {run.analyst_plan.reason ? `. ${run.analyst_plan.reason}` : ""}
          {run.analyst_plan.error ? `. ${run.analyst_plan.error}` : ""}
        </p>
      )}
      {run.evidence_gate && <EvidenceCheck gate={run.evidence_gate} evidence={run.evidence ?? []} />}
      {sections.filter(([, text]) => text).map(([title, text]) => (
        <details key={title}>
          <summary>{title}</summary>
          <pre className="prose">{text}</pre>
        </details>
      ))}
    </Panel>
  );
}

function gateLabel(gate: EvidenceGate) {
  if (gate.passed) return gate.enforced ? "supported" : "unchecked";
  return "held";
}

function EvidenceCheck({ gate, evidence, failedNote = " The bridge proposes no order for this decision.", failedLabel = "held" }: {
  gate: EvidenceGate;
  evidence: EvidenceItem[];
  failedNote?: string;
  failedLabel?: string;
}) {
  const tools = new Map(evidence.map((item) => [item.id, item.tool]));
  return (
    <div className="evidenceCheck">
      <p>
        <Badge value={gate.passed ? gateLabel(gate) : failedLabel} />{" "}
        {Math.round(gate.cited_share * 100)}% of claims cite evidence (minimum {Math.round(gate.min_cited_share * 100)}%),{" "}
        {gate.evidence_count} tool results recorded.
        {!gate.passed && failedNote}
      </p>
      {gate.reasons.length > 0 && (
        <ul className="reasons">
          {gate.reasons.map((reason) => <li key={reason}>{reason}</li>)}
        </ul>
      )}
      {gate.claims.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Claim</th>
              <th>Evidence</th>
              <th>Check</th>
            </tr>
          </thead>
          <tbody>
            {gate.claims.map((claim, index) => (
              <tr key={`${index}-${claim.text}`}>
                <td>{claim.text}</td>
                <td>
                  {claim.evidence.length === 0 ? "none" : claim.evidence.map((id) => (
                    <span key={id} className={claim.missing_evidence.includes(id) ? "missingEvidence" : undefined}
                      title={tools.get(id) ?? "not produced by this run"}>
                      {id}{tools.get(id) ? ` ${tools.get(id)}` : ""}{" "}
                    </span>
                  ))}
                </td>
                <td>
                  {claim.ok ? "ok" : claim.unmatched_numbers.length > 0
                    ? `not in evidence: ${claim.unmatched_numbers.join(", ")}`
                    : "no valid evidence"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function Broker({ onError }: { onError: (message: string | null) => void }) {
  const [broker, setBroker] = useState<BrokerData | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  async function load() {
    try {
      setBroker(await loadBrokerData());
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : "Unable to load broker data");
    }
  }

  useEffect(() => {
    load();
    const timer = window.setInterval(load, 30000);
    return () => window.clearInterval(timer);
  }, []);

  async function act(label: string, action: () => Promise<unknown>) {
    setBusy(label);
    onError(null);
    try {
      await action();
      await load();
    } catch (exc) {
      onError(exc instanceof Error ? exc.message : `Unable to ${label}`);
    } finally {
      setBusy(null);
    }
  }

  function decline(approvalId: string, title: string) {
    if (!window.confirm(`Decline "${title || approvalId}"? The order will not execute.`)) return;
    act("decline approval", () => declineTradeApproval(approvalId));
  }

  if (!broker) {
    return <p className="statusText">Loading broker data</p>;
  }
  const approvals = broker.approvals;
  const staleCount = approvals?.approvals.filter((a) => a.stale).length ?? 0;
  const realized = broker.realized;
  const strategies = Object.entries(realized?.by_strategy ?? {});

  return (
    <div className="grid two">
      {broker.errors.length > 0 && (
        <p className="errorText fullRow"><AlertTriangle size={16} /> {broker.errors.join("; ")}</p>
      )}
      <Panel title="Broker-Held Exits" icon={<ShieldCheck />}>
        <p className="panelNote">One-cancels-the-other take-profit and stop-loss orders held at the broker for filled entries.</p>
        <div className="panelActions">
          <button className="actionButton secondary" onClick={() => act("place exits", placeBrokerExits)} disabled={busy !== null} type="button">
            <ShieldCheck size={16} />
            {busy === "place exits" ? "Placing" : "Place Missing Exits"}
          </button>
          <button className="actionButton secondary" onClick={() => act("sync exits", syncBrokerExits)} disabled={busy !== null} type="button">
            <RefreshCw size={16} />
            {busy === "sync exits" ? "Syncing" : "Sync Exits"}
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Qty</th>
              <th>Stop</th>
              <th>Take profit</th>
              <th>Status</th>
              <th>Strategy</th>
              <th>Updated</th>
            </tr>
          </thead>
          <tbody>
            {broker.exits.length === 0 && (
              <tr><td colSpan={7}>No exits yet. A filled buy with a protection plan gets one at the next order sync.</td></tr>
            )}
            {broker.exits.map((exit) => (
              <tr key={exit.proposal_id} title={exit.reasons.join("; ")}>
                <td>{exit.symbol}</td>
                <td>{number(exit.quantity)}</td>
                <td>{exit.stop_loss_price ? money(exit.stop_loss_price) : "-"}</td>
                <td>{exit.take_profit_price ? money(exit.take_profit_price) : "-"}</td>
                <td>
                  <Badge value={exit.status} />
                  {exit.fill_price != null && <small> at {money(exit.fill_price)}</small>}
                  {exit.reasons.length > 0 && exit.status === "blocked" && <small> {exit.reasons[0]}</small>}
                </td>
                <td>{exit.strategy_id ?? "-"}</td>
                <td>{time(exit.updated_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Pending Approvals" icon={<ClipboardCheck />}>
        <p className="panelNote">
          {approvals == null
            ? "Approvals could not be read."
            : approvals.approvals_required == null
              ? "This broker has no approval step."
              : `Approval in the broker app is ${approvals.approvals_required ? "on" : "off"}. Pending longer than ${approvals.max_age_minutes} minutes counts as stale.`}
        </p>
        <div className="panelActions">
          <button className="actionButton secondary" onClick={() => {
            if (window.confirm(`Decline ${staleCount} stale approval(s)?`)) act("decline stale", declineStaleApprovals);
          }} disabled={busy !== null || staleCount === 0} type="button">
            <XCircle size={16} />
            {busy === "decline stale" ? "Declining" : `Decline Stale (${staleCount})`}
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>Order</th>
              <th>Details</th>
              <th>State</th>
              <th>Created</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {(approvals?.approvals.length ?? 0) === 0 && <tr><td colSpan={5}>Nothing is waiting for approval.</td></tr>}
            {approvals?.approvals.map((approval) => (
              <tr key={approval.approval_id}>
                <td>{approval.title || approval.symbol || shortId(approval.approval_id)}</td>
                <td>{approval.summary_lines.join(" · ") || "-"}</td>
                <td><Badge value={approval.stale ? "stale" : approval.state} /></td>
                <td>{time(approval.created_at)}</td>
                <td>
                  {approval.state === "pending" && (
                    <button className="tableButton danger" onClick={() => decline(approval.approval_id, approval.title)} disabled={busy !== null} type="button">
                      <XCircle size={14} />
                      Decline
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <h3 className="panelNote">Agent orders no proposal accounts for</h3>
        {broker.unknownOrders == null || !broker.unknownOrders.supported ? (
          <p className="panelNote">This broker cannot list agent-initiated orders.</p>
        ) : broker.unknownOrders.unknown.length === 0 ? (
          <p className="panelNote">None. Every agent order at the broker belongs to a proposal.</p>
        ) : (
          <table>
            <thead>
              <tr><th>Symbol</th><th>Side</th><th>Qty</th><th>State</th><th>Created</th></tr>
            </thead>
            <tbody>
              {broker.unknownOrders.unknown.map((order) => (
                <tr key={order.id}>
                  <td>{order.symbol ?? "-"}</td>
                  <td>{order.side ?? "-"}</td>
                  <td>{order.quantity ?? "-"}</td>
                  <td><Badge value={order.state ?? "unknown"} /></td>
                  <td>{time(order.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>
      <Panel title="Realized Results" icon={<LineChart />}>
        <p className="panelNote">
          {realized == null
            ? "Realized results could not be read."
            : !realized.supported
              ? "This broker reports no realized results."
              : realized.window
                ? `${realized.start} to ${realized.end}: ${money(realized.window.total)} realized over ${realized.window.trade_count} closing trades${realized.window.rate_pct == null ? "" : ` (${realized.window.rate_pct.toFixed(2)}%)`}.`
                : "No window total recorded."}
        </p>
        <div className="panelActions">
          <button className="actionButton secondary" onClick={() => act("refresh results", () => refreshRealizedResults(90))} disabled={busy !== null} type="button">
            <RefreshCw size={16} />
            {busy === "refresh results" ? "Asking broker" : "Refresh From Broker"}
          </button>
        </div>
        <table>
          <thead>
            <tr><th>Strategy</th><th>Realized</th><th>Trades</th><th>Win rate</th></tr>
          </thead>
          <tbody>
            {strategies.length === 0 && <tr><td colSpan={4}>No closed trades in the window.</td></tr>}
            {strategies.map(([strategy, result]) => (
              <tr key={strategy}>
                <td>{strategy}</td>
                <td>{money(result.realized_gain)}</td>
                <td>{result.trade_count}</td>
                <td>{result.win_rate == null ? "-" : `${(result.win_rate * 100).toFixed(0)}%`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
    </div>
  );
}

function Audit({ data }: { data: DashboardData }) {
  return (
    <Panel title="Audit Log" icon={<Activity />}>
      <table>
        <thead>
          <tr>
            <th>Event</th>
            <th>Payload</th>
            <th>Time</th>
          </tr>
        </thead>
        <tbody>
          {data.audit.map((event, index) => (
            <tr key={`${event.event_type}-${index}`}>
              <td>{event.event_type}</td>
              <td><code>{JSON.stringify(event.payload)}</code></td>
              <td>{time(event.created_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Panel>
  );
}

function Metric({ icon, label, value, detail, tone }: { icon: React.ReactNode; label: string; value: React.ReactNode; detail: string; tone?: "ok" | "warn" }) {
  return (
    <article className={`metric ${tone ?? ""}`}>
      <div className="metricIcon">{icon}</div>
      <div>
        <span>{label}</span>
        <strong>{value}</strong>
        <small>{detail}</small>
      </div>
    </article>
  );
}

function Panel({ title, icon, children }: { title: string; icon: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="panel">
      <h2>{icon}{title}</h2>
      {children}
    </section>
  );
}

function Badge({ value }: { value: string }) {
  return <span className={`badge ${value.replaceAll("_", "-")}`}>{value}</span>;
}

function riskLabel(summary?: DashboardSummary) {
  if (!summary) return "Unknown";
  if (!summary.account) return "Not synced";
  if (summary.account.buying_power <= 0) return "Constrained";
  if (summary.running_task_count > 5) return "Busy";
  return "Ready";
}

function money(value?: number | null) {
  if (typeof value !== "number") return "$0";
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 }).format(value);
}

function number(value?: number | null) {
  if (typeof value !== "number") return "0";
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: 4 }).format(value);
}

function dailyRealized(value: unknown) {
  if (!value || typeof value !== "object") return "-";
  const realized = value as { realized_gain?: number; trade_count?: number };
  if (typeof realized.realized_gain !== "number") return "-";
  const sign = realized.realized_gain < 0 ? "-" : "";
  return `${sign}$${Math.abs(realized.realized_gain).toFixed(2)} (${realized.trade_count ?? 0})`;
}

function dailyCost(value: unknown, key: "llm_tokens" | "llm_cost_usd") {
  if (!value || typeof value !== "object") return "-";
  const amount = (value as Record<string, unknown>)[key];
  if (typeof amount !== "number") return "-";
  return key === "llm_cost_usd" ? `$${amount.toFixed(2)}` : amount.toLocaleString("en-US");
}

function metric(value: unknown) {
  return typeof value === "number" ? value.toFixed(2).replace(/\.00$/, "") : "0";
}

function marketRegime(value: unknown) {
  if (!value || typeof value !== "object" || !("market_regime" in value)) return "-";
  const regimes = (value as { market_regime?: Record<string, unknown> }).market_regime;
  const first = regimes ? Object.keys(regimes)[0] : "";
  return first || "-";
}

function parameterSummary(value: Record<string, unknown>) {
  const keys = ["min_momentum", "max_volatility", "target_notional"];
  return keys
    .filter((key) => value[key] !== undefined)
    .map((key) => `${key.replaceAll("_", " ")} ${value[key]}`)
    .join(", ") || "-";
}

function researchParameterSummary(value: Record<string, unknown>) {
  return Object.entries(value)
    .map(([key, item]) => `${key.replaceAll("_", " ")} ${Array.isArray(item) ? item.join("+") : String(item)}`)
    .join(", ") || "-";
}

function toNumber(value: unknown) {
  return typeof value === "number" ? value : null;
}

function shortId(value: string) {
  return value.length > 14 ? `${value.slice(0, 10)}...` : value;
}

function time(value?: string | null) {
  if (!value) return "-";
  return new Date(value).toLocaleString();
}

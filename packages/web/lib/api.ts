export type Agent = {
  id: string;
  name: string;
  role: string;
  created_at: string;
};

export type AgentTask = {
  id: string;
  agent_id: string;
  kind: string;
  status: string;
  payload: Record<string, unknown>;
  result?: Record<string, unknown> | null;
  error?: string | null;
  created_at: string;
  started_at?: string | null;
  completed_at?: string | null;
};

export type AccountState = {
  buying_power: number;
  cash: number;
  equity: number;
  updated_at: string;
};

export type PortfolioPosition = {
  symbol: string;
  quantity: number;
  average_price: number;
  updated_at: string;
};

export type OrderProposal = {
  cross_strategies?: string[];
  execution_policy?: { checks?: { paper_automatic?: boolean } } | null;
  dispatch_reserved_at?: string | null;
  id: string;
  agent_id: string;
  symbol: string;
  side: "buy" | "sell";
  quantity: number;
  order_type: "market" | "limit";
  limit_price?: number | null;
  rationale: string;
  strategy_id?: string | null;
  status: string;
  protection_plan?: {
    required: boolean;
    stop_loss_price?: number | null;
    take_profit_price?: number | null;
    max_loss_pct?: number | null;
    notes: string;
  } | null;
  risk?: {
    approved: boolean;
    reasons: string[];
    checks: Record<string, unknown>;
  } | null;
  protection?: {
    approved: boolean;
    reasons: string[];
    checks: Record<string, unknown>;
  } | null;
  broker_review?: {
    approved: boolean;
    warnings: string[];
    estimated_notional?: number | null;
  } | null;
  created_at: string;
  updated_at: string;
};

export type BacktestRecord = {
  id: string;
  strategy_id: string;
  symbol: string;
  config: Record<string, unknown>;
  metrics: Record<string, unknown>;
  created_at: string;
};

export type BrokerOrder = {
  broker_order_id: string;
  proposal_id: string;
  symbol: string;
  side: "buy" | "sell";
  status: string;
  submitted_quantity: number;
  filled_quantity: number;
  average_fill_price?: number | null;
  observed_at: string;
};

export type AuditEvent = {
  id?: number;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: string;
};

export type DashboardSummary = {
  account: AccountState | null;
  agent_count: number;
  pending_task_count: number;
  running_task_count: number;
  proposal_count: number;
  backtest_count: number;
  observation_count: number;
  open_position_count: number;
  recent_proposals: OrderProposal[];
  positions: PortfolioPosition[];
};

export type ObservationRecord = {
  id: string;
  symbol: string;
  strategy_id: string;
  trigger_kind: string;
  timeframe?: string | null;
  risk_level?: string | null;
  rationale: string;
  evidence: Record<string, unknown>;
  follow_up: Record<string, unknown>;
  status: string;
  created_at: string;
  updated_at: string;
};

export type StrategyScore = {
  total_cost: number | null;
  turnover: number | null;
  dividends_included: boolean | null;
  benchmarks: Record<string, number | null>;
  survivorship: string | null;
  validation_status: "proven" | "unproven";
  validation: {
    basis?: string;
    permutation_p?: number | null;
    sharpe_95?: [number, number] | null;
    walk_forward?: { positive: number; total: number };
  };
  warnings: string[];
  backtest_id: string;
  strategy_id: string;
  symbol: string;
  score: number | null;
  rank: number | null;
  return_pct: number | null;
  max_drawdown_pct: number | null;
  out_of_sample_return_pct?: number | null;
  trade_count: number | null;
  rejected_trade_count: number | null;
  directional_hit_rate?: number | null;
  broker_realized_gain?: number | null;
  broker_trade_count?: number | null;
  broker_win_rate?: number | null;
  reasons: string[];
};

export type BrokerExit = {
  proposal_id: string;
  strategy_id?: string | null;
  broker_order_id?: string | null;
  symbol: string;
  quantity: number;
  take_profit_price: number;
  stop_loss_price: number;
  status: string;
  reasons: string[];
  fill_price?: number | null;
  created_at: string;
  updated_at: string;
};

export type TradeApproval = {
  approval_id: string;
  state: string;
  title: string;
  summary_lines: string[];
  symbol?: string | null;
  created_at?: string | null;
  expires_at?: string | null;
  stale: boolean;
};

export type BrokerApprovals = {
  approvals_required: boolean | null;
  max_age_minutes: number;
  approvals: TradeApproval[];
};

export type UnknownAgentOrder = {
  id: string;
  symbol?: string | null;
  side?: string | null;
  quantity?: string | null;
  state?: string | null;
  created_at?: string | null;
};

export type RealizedResults = {
  supported: boolean;
  start?: string;
  end?: string;
  trade_span?: string;
  window?: { total: number; rate_pct?: number | null; trade_count: number } | null;
  by_strategy?: Record<string, { realized_gain: number; trade_count: number; win_rate?: number | null }>;
};

export type BrokerData = {
  exits: BrokerExit[];
  approvals: BrokerApprovals | null;
  unknownOrders: { supported: boolean; unknown: UnknownAgentOrder[] } | null;
  realized: RealizedResults | null;
  errors: string[];
};

export type EquityQuote = {
  symbol: string;
  bid_price?: number | null;
  ask_price?: number | null;
  last_trade_price?: number | null;
  previous_close?: number | null;
  updated_at: string;
};

export type EquityTradability = {
  symbol: string;
  state: string;
  reason?: string | null;
  updated_at: string;
};

export type WorkerRunSummary = {
  processed: number;
  succeeded: number;
  failed: number;
};

export type PortfolioSyncResult = {
  account: AccountState;
  positions: PortfolioPosition[];
  position_count: number;
};

export type BrokerOrderSyncResult = {
  checked: number;
  reconciled: number;
  skipped: Array<Record<string, unknown>>;
  orders: Array<Record<string, unknown>>;
};

export type LiveSafetyIssue = {
  code: string;
  severity: "info" | "warning" | "error";
  message: string;
  details: Record<string, unknown>;
};

export type LiveSafetyReport = {
  checked_at: string;
  passed: boolean;
  issue_count: number;
  issues: LiveSafetyIssue[];
  checks: Record<string, unknown>;
};

export type DailyReviewReport = {
  id: string;
  report_date: string;
  generated_at: string;
  account_summary: Record<string, unknown>;
  trade_summary: Record<string, unknown>;
  risk_summary: Record<string, unknown> & {
    context?: {
      risk_contributions: Record<string, number>;
      drawdowns: { peak: string; trough: string; recovery: string | null; depth: number; duration_days: number }[];
      correlation: { converging: boolean | null; recent?: number; prior?: number };
    };
  };
  performance_summary: Record<string, unknown>;
  anomalies: string[];
  next_observation_focus: Array<Record<string, unknown>>;
  notes: string;
};

export type StrategyParameterSnapshot = {
  id: string;
  strategy_id: string;
  parameters: Record<string, unknown>;
  source: string;
  active: boolean;
  created_at: string;
  approved_change_id?: string | null;
};

export type StrategyParameterChange = {
  id: string;
  strategy_id: string;
  proposed_parameters: Record<string, unknown>;
  rationale: string;
  evidence: Record<string, unknown>;
  status: string;
  proposed_by?: string | null;
  approved_by?: string | null;
  rejection_reason?: string | null;
  created_at: string;
  updated_at: string;
  approved_snapshot_id?: string | null;
};

export type ResearchRun = {
  selection?: { reason:string; signals?:Record<string, number> };
  id: string;
  symbol: string;
  trade_date: string;
  status: "running" | "completed" | "failed";
  agent_id?: string | null;
  analysts: string[];
  resumed_from_step?: number | null;
  provider: string;
  deep_model: string;
  quick_model: string;
  reports: Record<string, string>;
  investment_debate: string;
  investment_plan: string;
  trader_plan: string;
  trader_proposal?: Record<string, unknown> | null;
  risk_debate: string;
  final_decision: string;
  rating?: string | null;
  portfolio_decision?: Record<string, unknown> | null;
  past_context: string;
  error?: string | null;
  created_at: string;
  duration_seconds?: number | null;
  proposal_id?: string | null;
  bridge_outcome?: string | null;
  evidence?: EvidenceItem[];
  evidence_gate?: EvidenceGate | null;
  analyst_plan?: AnalystPlan | null;
};

export type AnalystPlan = {
  mode: "dynamic";
  approved_analysts: string[];
  approved_max_tool_rounds: number;
  analysts: string[];
  max_tool_rounds: number;
  reason: string;
  error?: string | null;
  dropped?: string[];
};

export type EvidenceItem = {
  id: string;
  tool: string;
  args: Record<string, unknown>;
  text?: string;
};

export type CheckedClaim = {
  text: string;
  evidence: string[];
  valid_evidence: string[];
  missing_evidence: string[];
  unmatched_numbers: string[];
  ok: boolean;
};

export type EvidenceGate = {
  passed: boolean;
  enforced: boolean;
  cited_share: number;
  min_cited_share: number;
  evidence_count: number;
  claims: CheckedClaim[];
  reasons: string[];
};

export type DecisionOutcome = {
  research_run_id: string;
  symbol: string;
  trade_date: string;
  rating: string;
  benchmark: string;
  holding_days: number;
  raw_return: number;
  alpha_return: number;
  resolution_date: string;
  reflection: string;
};

export type BridgeResult = {
  research_run_id: string;
  proposal_id?: string | null;
  action: string;
  reason: string;
};

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

export function researchReportUrl(runId: string): string {
  return `${API_BASE_URL}/research/runs/${encodeURIComponent(runId)}/report`;
}

export async function getJson<T>(path: string): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, { cache: "no-store" });
  if (!response.ok) {
    throw new Error(`${response.status} ${response.statusText}`);
  }
  return response.json() as Promise<T>;
}

// Changes need the API token when TRADING_PLATFORM_API_TOKEN is set on the server.
// The operator stores it in this browser (localStorage "tradingPlatformApiToken")
// rather than baking it into the bundle; NEXT_PUBLIC_API_TOKEN is a local-dev fallback.
function apiToken(): string | undefined {
  const stored = typeof window === "undefined" ? null : window.localStorage.getItem("tradingPlatformApiToken");
  return stored || process.env.NEXT_PUBLIC_API_TOKEN || undefined;
}

export async function postJson<T>(path: string, body: unknown): Promise<T> {
  const token = apiToken();
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}) },
    body: JSON.stringify(body)
  });
  if (!response.ok) {
    throw new Error(`${response.status} ${response.statusText}`);
  }
  return response.json() as Promise<T>;
}

export type WorkerLiveness = {
  state: "never_seen" | "healthy" | "stale" | "recovering";
  heartbeat_at: string | null;
  cycles_blocked: boolean;
  reconciliation_required?: boolean;
  recovery_error?: string | null;
};

export function loadWorkerLiveness() {
  return getJson<WorkerLiveness>("/worker/liveness");
}

export function loadHaltStatus() {
  return getJson<{ halted: boolean; flags: string[] }>("/live/halt");
}

export async function loadDashboardData() {
  const [summary, agents, tasks, proposals, backtests, brokerOrders, audit, scores, observations, safety, dailyReports, parameterSnapshots, parameterChanges, researchRuns, outcomes, capabilities] = await Promise.all([
    getJson<DashboardSummary>("/dashboard/summary"),
    getJson<{ agents: Agent[] }>("/agents"),
    getJson<{ tasks: AgentTask[] }>("/agents/tasks?limit=25"),
    getJson<{ proposals: OrderProposal[] }>("/orders/proposals?limit=25"),
    getJson<{ backtests: BacktestRecord[] }>("/backtests?limit=25"),
    getJson<{ broker_orders: BrokerOrder[] }>("/broker/orders?limit=25"),
    getJson<{ events: AuditEvent[] }>("/audit"),
    postJson<{ scores: StrategyScore[] }>("/backtests/scores", { limit: 10 }),
    getJson<{ observations: ObservationRecord[] }>("/observations?limit=25"),
    postJson<LiveSafetyReport>("/live/safety-check", {}),
    getJson<{ reports: DailyReviewReport[] }>("/reports/daily?limit=10"),
    getJson<{ snapshots: StrategyParameterSnapshot[] }>("/strategy-parameters/snapshots?limit=10"),
    getJson<{ changes: StrategyParameterChange[] }>("/strategy-parameters/changes?limit=10"),
    getJson<{ runs: ResearchRun[] }>("/research/runs?limit=25"),
    getJson<{ outcomes: DecisionOutcome[] }>("/research/outcomes?limit=25"),
    getJson<{ broker: string; reads: boolean; paper: boolean; live: boolean; support: Record<string, boolean> }>("/broker/capabilities"),
  ]);

  return {
    capabilities,
    summary,
    agents: agents.agents,
    tasks: tasks.tasks,
    proposals: proposals.proposals,
    backtests: backtests.backtests,
    brokerOrders: brokerOrders.broker_orders,
    audit: audit.events.slice(0, 25),
    scores: scores.scores,
    observations: observations.observations,
    safety,
    dailyReports: dailyReports.reports,
    parameterSnapshots: parameterSnapshots.snapshots,
    parameterChanges: parameterChanges.changes,
    researchRuns: researchRuns.runs,
    outcomes: outcomes.outcomes
  };
}

export async function runWorkerOnce(limit = 10) {
  return postJson<WorkerRunSummary>(`/worker/run-once?limit=${limit}`, {});
}

export async function syncPortfolio() {
  return postJson<PortfolioSyncResult>("/broker/sync-portfolio", {});
}

export async function syncBrokerOrders(limit = 50) {
  return postJson<BrokerOrderSyncResult>(`/broker/sync-orders?limit=${limit}`, {});
}

export async function cancelOrderProposal(proposalId: string) {
  return postJson<OrderProposal>(`/orders/proposals/${proposalId}/cancel`, {});
}

export async function runRiskReview(proposalId: string) {
  return postJson<OrderProposal>(`/orders/proposals/${proposalId}/risk-review`, {});
}

export async function reviewProtection(proposalId: string) {
  return postJson<OrderProposal>(`/orders/proposals/${proposalId}/protection-review`, {});
}

export async function runBrokerReview(proposalId: string) {
  return postJson<OrderProposal>(`/orders/proposals/${proposalId}/broker-review`, {});
}

export async function runPolicyReview(proposalId: string) {
  return postJson<OrderProposal>(`/orders/proposals/${proposalId}/policy-review`, {});
}

export async function approveOrderProposal(proposalId: string, approvedBy?: string) {
  return postJson<OrderProposal>(`/orders/proposals/${proposalId}/approve`, { approved_by: approvedBy ?? null });
}

export async function submitOrderProposal(proposalId: string) {
  return postJson<OrderProposal>(`/orders/proposals/${proposalId}/submit`, {});
}

export async function fetchBrokerQuotes(symbols: string[]) {
  return postJson<{ quotes: EquityQuote[] }>("/broker/quotes", { symbols });
}

export async function fetchBrokerTradability(symbols: string[]) {
  return postJson<{ tradability: EquityTradability[] }>("/broker/tradability", { symbols });
}

export async function queueAgentTask(agentId: string, kind: string, payload: Record<string, unknown>) {
  return postJson<AgentTask>("/agents/tasks", { agent_id: agentId, kind, payload });
}

export async function proposeFromResearch(runId: string) {
  return postJson<BridgeResult>(`/research/runs/${runId}/propose`, {});
}

export async function runLiveSafetyCheck() {
  return postJson<LiveSafetyReport>("/live/safety-check", {});
}

export async function generateDailyReview() {
  return postJson<DailyReviewReport>("/reports/daily", {});
}

export async function createParameterSnapshot(body: {
  strategy_id: string;
  parameters: Record<string, unknown>;
  source?: string;
  active?: boolean;
}) {
  return postJson<StrategyParameterSnapshot>("/strategy-parameters/snapshots", body);
}

export async function proposeParameterChange(body: {
  strategy_id: string;
  proposed_parameters: Record<string, unknown>;
  rationale?: string;
  evidence?: Record<string, unknown>;
  proposed_by?: string | null;
}) {
  return postJson<StrategyParameterChange>("/strategy-parameters/changes", body);
}

export async function approveParameterChange(changeId: string, approvedBy?: string) {
  return postJson<StrategyParameterChange>(`/strategy-parameters/changes/${changeId}/approve`, { approved_by: approvedBy ?? null });
}

export async function rejectParameterChange(changeId: string, reason: string, approvedBy?: string) {
  return postJson<StrategyParameterChange>(`/strategy-parameters/changes/${changeId}/reject`, {
    approved_by: approvedBy ?? null,
    reason
  });
}

// Broker oversight reads ask the broker itself, so one failing must not blank the rest.
export async function loadBrokerData(): Promise<BrokerData> {
  const [exits, approvals, unknownOrders, realized] = await Promise.allSettled([
    getJson<{ exits: BrokerExit[] }>("/broker/exits"),
    getJson<BrokerApprovals>("/broker/approvals"),
    getJson<{ supported: boolean; unknown: UnknownAgentOrder[] }>("/broker/agent-orders/unknown"),
    getJson<RealizedResults>("/broker/realized-results")
  ]);
  const errors: string[] = [];
  const value = <T,>(label: string, result: PromiseSettledResult<T>): T | null => {
    if (result.status === "fulfilled") return result.value;
    errors.push(`${label}: ${result.reason instanceof Error ? result.reason.message : String(result.reason)}`);
    return null;
  };
  return {
    exits: value("exits", exits)?.exits ?? [],
    approvals: value("approvals", approvals),
    unknownOrders: value("unknown orders", unknownOrders),
    realized: value("realized results", realized),
    errors
  };
}

export async function placeBrokerExits() {
  return postJson<{ enabled: boolean; placed: unknown[]; blocked: unknown[] }>("/broker/exits/place", {});
}

export async function syncBrokerExits() {
  return postJson<{ changed: unknown[] }>("/broker/exits/sync", {});
}

export async function declineTradeApproval(approvalId: string) {
  return postJson<{ approval_id: string; declined: boolean }>(`/broker/approvals/${encodeURIComponent(approvalId)}/decline`, {});
}

export async function declineStaleApprovals() {
  return postJson<{ declined: string[] }>("/broker/approvals/decline-stale", {});
}

export async function refreshRealizedResults(days = 90) {
  return getJson<RealizedResults>(`/broker/realized-results?refresh=true&days=${days}`);
}

export type GoldenCase = {
  id: string;
  research_run_id: string;
  symbol: string;
  trade_date: string;
  sources: string[];
  original_rating?: string | null;
  selection: string;
  selection_score: number;
  outcome: Record<string, number | string | null>;
  input_summary: { bar_count?: number; news_count?: number; fundamentals_as_of?: string | null; last_bar?: string | null };
  status: "candidate" | "approved" | "rejected";
  reviewed_by?: string | null;
  review_note: string;
  created_at: string;
};

export type EvalMetrics = {
  case_count: number;
  completed_count: number;
  failed_count: number;
  directional_count: number;
  hit_rate: number | null;
  mean_directional_alpha: number | null;
  by_rating: Record<string, { count: number; hit_rate: number | null; mean_outcome_return: number | null }>;
  gate_pass_rate: number | null;
  total_tokens: number;
  mean_tokens: number | null;
  original_hit_rate: number | null;
};

export type EvalRun = {
  id: string;
  label: string;
  status: "running" | "completed" | "failed";
  parameters: Record<string, unknown>;
  parameter_snapshot_id?: string | null;
  change_id?: string | null;
  case_ids: string[];
  metrics: Partial<EvalMetrics>;
  error?: string | null;
  created_at: string;
};

export type EvalSummary = {
  eval_id: string;
  label: string;
  status: string;
  case_count?: number;
  completed_count?: number;
  failed_count?: number;
  hit_rate?: number | null;
  mean_directional_alpha?: number | null;
  gate_pass_rate?: number | null;
  total_tokens?: number;
};

export type EvalSide = { rating: string | null; hit: boolean | null; gate_passed: boolean | null; total_tokens: number; error: string | null } | null;

export type EvalComparison = {
  base: EvalSummary;
  candidate: EvalSummary;
  delta: Record<string, number | null>;
  changed_count: number;
  shared_case_count: number;
  rows: {
    case_id: string;
    symbol: string;
    trade_date: string;
    selection: string;
    outcome_return: number | null;
    base: EvalSide;
    candidate: EvalSide;
    changed: boolean;
  }[];
};

export type ChangeApproval = {
  change_id: string;
  ready_to_approve: boolean;
  reason: string | null;
  change_eval: EvalSummary | null;
  active_eval: EvalSummary | null;
  comparison: EvalComparison | null;
};

export async function loadEvalData() {
  const [cases, evals, changes] = await Promise.all([
    getJson<{ cases: GoldenCase[] }>("/research/golden"),
    getJson<{ evals: EvalRun[] }>("/research/evals?limit=25"),
    getJson<{ changes: StrategyParameterChange[] }>("/strategy-parameters/changes?strategy_id=llm_multi_agent_v1&status=proposed&limit=20")
  ]);
  const approvals = await Promise.all(
    changes.changes.map((change) => getJson<ChangeApproval>(`/strategy-parameters/changes/${encodeURIComponent(change.id)}/eval`))
  );
  return { cases: cases.cases, evals: evals.evals, changes: changes.changes, approvals };
}

export async function mineGoldenCases(threshold = 0.02, perSelection = 10) {
  return postJson<{ added: number }>("/research/golden/mine", { threshold, per_selection: perSelection });
}

export async function reviewGoldenCase(caseId: string, approve: boolean, note = "") {
  return postJson<GoldenCase>(`/research/golden/${encodeURIComponent(caseId)}/${approve ? "approve" : "reject"}`, { note });
}

export async function compareEvals(base: string, candidate: string) {
  return getJson<EvalComparison>(`/research/evals/compare?base=${encodeURIComponent(base)}&candidate=${encodeURIComponent(candidate)}`);
}

export const CAUSE_CATEGORIES = [
  "stale_or_missing_data",
  "broker_auth",
  "broker_rejection",
  "stale_order",
  "reconciliation_drift",
  "configuration",
  "llm_budget_or_provider",
  "external_outage",
  "code_bug",
  "unknown"
] as const;

export type TriageDiagnosis = {
  likely_cause: string;
  cause_category: string;
  next_step: string;
  next_step_action: string;
  confidence: "low" | "medium" | "high";
  claims: { text: string; evidence: string[] }[];
};

export type Incident = {
  id: string;
  kind: string;
  title: string;
  details: Record<string, unknown>;
  sources: string[];
  occurrences: number;
  status: "open" | "diagnosed" | "resolved";
  diagnosis?: TriageDiagnosis | null;
  diagnosis_error?: string | null;
  evidence?: EvidenceItem[];
  evidence_gate?: EvidenceGate | null;
  diagnosed_at?: string | null;
  confirmed_cause?: string | null;
  confirmed_category?: string | null;
  created_at: string;
  last_seen_at: string;
};

export type TriageCase = {
  id: string;
  incident_id: string;
  kind: string;
  title: string;
  confirmed_category: string;
  confirmed_cause: string;
  original_category?: string | null;
  status: "candidate" | "approved" | "rejected";
  created_at: string;
};

export async function loadTriageData() {
  const [incidents, cases, evals] = await Promise.all([
    getJson<{ incidents: Incident[] }>("/incidents?limit=50"),
    getJson<{ cases: TriageCase[] }>("/triage/cases"),
    getJson<{ evals: EvalRun[] }>("/research/evals?suite=triage&limit=10")
  ]);
  return { incidents: incidents.incidents, cases: cases.cases, evals: evals.evals };
}

export async function loadIncident(incidentId: string) {
  return getJson<Incident>(`/incidents/${encodeURIComponent(incidentId)}`);
}

export async function askTriage(title: string, description: string) {
  return postJson<Incident>("/incidents", { title, description, diagnose: true });
}

export async function diagnoseIncident(incidentId: string) {
  return postJson<Incident>(`/incidents/${encodeURIComponent(incidentId)}/diagnose`, {});
}

export async function resolveIncident(incidentId: string, category: string, cause: string) {
  return postJson<Incident>(`/incidents/${encodeURIComponent(incidentId)}/resolve`, { category, cause });
}

export async function reviewTriageCase(caseId: string, approve: boolean) {
  return postJson<TriageCase>(`/triage/cases/${encodeURIComponent(caseId)}/${approve ? "approve" : "reject"}`, {});
}

export type DeskAnswer = {
  answer: string;
  confidence: "low" | "medium" | "high";
  claims: { text: string; evidence: string[] }[];
};

export type DeskQuestion = {
  id: string;
  question: string;
  asked_by?: string | null;
  answer?: DeskAnswer | null;
  error?: string | null;
  evidence?: EvidenceItem[];
  evidence_gate?: EvidenceGate | null;
  usage?: Record<string, unknown>;
  created_at: string;
};

export async function listDeskQuestions() {
  return (await getJson<{ questions: DeskQuestion[] }>("/desk/questions?limit=30")).questions;
}

export async function loadDeskQuestion(questionId: string) {
  return getJson<DeskQuestion>(`/desk/questions/${encodeURIComponent(questionId)}`);
}

export async function askDesk(question: string) {
  return postJson<DeskQuestion>("/desk/questions", { question });
}

export type CreditGroup = { decisions: number; reliability: number };

export type CreditRecord = {
  key: string;
  role: string;
  agent_id: string;
  model: string;
  prompt_version: string;
  decisions: number;
  weighted_decisions: number;
  balance: number;
  reliability: number;
  interval: [number, number];
  tier: "probation" | "watch" | "standard" | "trusted";
  hit_rate: number | null;
  hold_rate: number | null;
  review_rate?: number | null;
  by_sector: Record<string, CreditGroup>;
  by_regime: Record<string, CreditGroup>;
};

export type CreditBoard = {
  mode: string;
  scope: "decisions" | "backtest";
  as_of: string | null;
  agents: CreditRecord[];
  tiers: Record<string, CreditTierState>;
};

export type CreditTierState = {
  key: string;
  tier: string;
  computed_tier: string;
  pending_tier: string | null;
  requested_at: string | null;
  approved_by: string | null;
};

export type CreditEntry = {
  id: string;
  kind: "direction" | "money";
  key: string;
  research_run_id: string;
  symbol: string;
  trade_date: string;
  resolution_date: string;
  rating: string | null;
  scope: string;
  z: number | null;
  r_multiple: number | null;
  points: number;
};

export async function getAgentCredit(scope: "decisions" | "backtest" = "decisions") {
  return getJson<CreditBoard>(`/agents/credit?scope=${scope}`);
}

export async function approveCreditTier(key: string, approvedBy: string, expected_tier: string) {
  return postJson<CreditTierState>("/agents/credit/tiers/approve", { key, approved_by: approvedBy, expected_tier });
}

export async function getCreditLedger(key: string) {
  return getJson<{ key: string; entries: CreditEntry[] }>(`/agents/credit/ledger?key=${encodeURIComponent(key)}`);
}

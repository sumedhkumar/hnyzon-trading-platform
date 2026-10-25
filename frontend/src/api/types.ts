/** Response shapes the dashboard relies on (the server documents them in docs/ui-api.md; request bodies are generated in schema.ts). */

export type Environment = "PAPER" | "DEMO" | "LIVE";

export interface Meta {
  version: string;
  environment: Environment;
  live_execution_enabled: boolean;
  single_tenant: boolean;
  auth_mode?: "none" | "local" | "jwt";
  disclaimer?: string;
}

export interface SafetyCheck {
  id: string;
  label: string;
  ok: boolean | null;
  detail: string;
  blocking: boolean;
}

export interface BrokerInfo {
  key: string;
  venue: string;
  environment: Environment;
  label: string;
  connected: boolean;
  detail: string;
  account_ref: string;
  account?: {
    currency: string;
    balance: string;
    equity: string;
    realized_pnl_today: string;
    floating_pnl: string;
    free_margin: string | null;
    as_of: string;
  } | null;
}

export interface DecisionSummary {
  id: string;
  created_at: string;
  status: string;
  status_label: string;
  instrument: string | null;
  timeframe: string | null;
  strategy_id: string;
  strategy: string | null;
  direction: string | null;
  take: boolean | null;
  confidence: number | null;
  ai_reviewed: boolean | null;
  block_reason: string | null;
  mode: string;
  risk_action: string | null;
  size: string | null;
  cached_judgment: boolean;
  headline: string;
}

export interface Overview {
  safety: { level: "ok" | "attention" | "blocked"; headline: string; checks: SafetyCheck[] };
  environment: Environment;
  live_execution_enabled: boolean;
  kill_switch: { engaged: boolean; reason: string | null; by: string | null; at: string | null };
  brokers: BrokerInfo[];
  services: { name: string; state: string; detail: string; critical: boolean }[];
  today: { decisions: number; taken: number; executed: number; vetoed: number; pnl_r: string; open_positions: number; llm_usd: string };
  pending_approvals: string[];
  recent_decisions: DecisionSummary[];
  calibration: { strategy: string; state: string; status: string; ece: string | null; samples: number }[];
  auto_strategies: string[];
  notifications_failed_24h: number;
}

export interface Claim {
  text: string;
  provenance: "live" | "model_reasoning";
}

export interface AnalystReport {
  agent: string;
  headline?: string;
  bias?: string;
  claims?: Claim[];
  failed?: boolean;
  error?: string;
}

export interface RiskReason {
  rule: string;
  outcome: "pass" | "reduce" | "veto" | "note";
  detail: string;
}

export interface DecisionDetail extends Omit<DecisionSummary, "confidence"> {
  trigger: { id: string; source: string; mode: string; effective_mode: string; direction: string | null; bar_time: string | null; received_at: string } | null;
  verdict: { thesis?: string; invalidation?: string; risk_notes?: string; evidence?: string[]; confidence?: number; advisory_levels?: Record<string, string | null> | null };
  reason_chain: { stage: string; text: string }[];
  confidence: { value: number | null; calibration_status: string; ece: string | null; samples: number; note: string };
  analysts: AnalystReport[];
  risk: {
    action: string;
    size: string;
    sl: string | null;
    tp: string | null;
    entry_price: string | null;
    risk_amount: string | null;
    requires_manual_confirm: boolean;
    calibration_status: string;
    ruleset_version: string;
    reasons: RiskReason[];
  } | null;
  skills: { slug: string; version: string }[];
  prompt_version: string | null;
  model_id: string | null;
  context_hash: string | null;
  cost: { calls: number; usd: string; unpriced_calls: number } | null;
  execution: { intent_id: string; venue: string; environment: string; side: string; qty: string; position: { id: string; status: string; entry_price: string; close_price: string | null; close_reason: string | null } | null } | null;
  outcome: { result: string; r_multiple: string; pnl: string; fees: string | null } | null;
  baseline: { would_take: boolean; r_multiple: string | null; result: string | null; exit_reason: string | null } | null;
  action: { action: string; actor: string; at: string } | null;
  execute: { can_execute: boolean; reasons: string[] };
}

export interface ReplayStage {
  stage: string;
  title: string;
  saw: Record<string, unknown>;
  produced: string[];
}

export interface PositionRow {
  id: string;
  decision_id: string;
  strategy: string | null;
  instrument: string;
  venue: string;
  environment: Environment;
  side: string;
  qty: string;
  entry_price: string;
  sl: string | null;
  tp: string | null;
  status: string;
  opened_at: string;
  closed_at: string | null;
  close_price: string | null;
  close_reason: string | null;
  unrealized_pnl: string | null;
  origin: string;
}

export interface Strategy {
  id: string;
  name: string;
  instrument: string;
  timeframe: string;
  trigger_mode: string;
  profile: string;
  state: string;
  execution_mode: "manual" | "auto";
  broker_key: string | null;
  rule: string | null;
  skills: { slug: string; version: string; name: string }[];
  decisions: number;
  calibration: { status: string; ece: string | null; samples: number };
  config?: Record<string, unknown>;
  promotion?: { qualified: boolean; criteria: { name: string; ok: boolean; detail: string }[] };
  policy?: { min_paper_trades: number; min_paper_days: number; max_drawdown_r: string };
  auto_checklist?: { id: string; label: string; ok: boolean | null; detail: string; required: boolean }[];
}

export interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

export interface ChartFrame {
  instrument: string;
  timeframe: string;
  as_of: string;
  tick: { bid: string; ask: string; time: string } | null;
  candles: Candle[];
  markers: { kind: "trigger" | "entry" | "exit"; time: string; price?: string; direction?: string | null; reason?: string | null; id: string }[];
}

export interface Metrics {
  trades: number;
  wins: number;
  losses: number;
  win_rate: string | null;
  expectancy_r: string | null;
  profit_factor: string | null;
  max_drawdown_r: string;
  total_r: string;
  total_pnl: string;
  warnings: string[];
}

export interface ProgressEvent {
  trigger_id: string;
  run_id: string;
  stage: string;
  detail: string;
}

// Pure presentation logic for the overview's in-flight list (DEV-1222).
//
// No React, no fetching, no clock — the caller passes the time — so the
// whole module can be loaded directly by `node --test`. The two imports
// below are the only ones, and the runtime one carries its `.ts`
// extension because Node's ESM resolver does not add extensions.

import type { Gate, ModelInfo, Spec, SpecDetailResponse, Task } from "../types/api";
import { isTerminalStatus } from "./specStatus.ts";

export type StepState = "waiting" | "running" | "queued";

export interface Row {
  id: string;
  title: string;
  state: StepState;
  step: string;
  agent: string | null;
  since: string | null;
  gateIds: string[];
  done: number;
  total: number;
}

const GATE_LABELS: Record<string, string> = {
  plan_approval: "Plan approval",
  design_approval: "Design approval",
  code_review: "Code review",
  release_approval: "Release approval",
  clarification: "Clarification",
  spend_ceiling: "Spend ceiling",
};

const RUNNING_STATUSES = new Set(["running", "in_progress"]);
const DONE_STATUSES = new Set(["done", "completed", "skipped"]);

const STATE_RANK: Record<StepState, number> = { waiting: 0, running: 1, queued: 2 };

function gateLabel(gateType: string): string {
  const known = GATE_LABELS[gateType];
  if (known) return known;
  return gateType.replace(/_/g, " ");
}

function capitalise(role: string): string {
  if (role.length === 0) return role;
  return role.charAt(0).toUpperCase() + role.slice(1);
}

function emptyRow(spec: Spec): Row {
  return {
    id: spec.id,
    title: spec.title,
    state: "running",
    step: "Between steps",
    agent: null,
    since: spec.updated_at,
    gateIds: [],
    done: 0,
    total: 0,
  };
}

// When the last thing in the spec ended: a task, or a gate that was answered.
// The spec's own `updated_at` only moves with its status, so a spec that has
// been executing for an hour would seem to have been between two steps so long.
function lastEnd(spec: Spec, detail: SpecDetailResponse): string {
  const ends = [
    ...(detail.tasks || []).map((t) => t.completed_at),
    ...(detail.all_gates || []).map((g) => g.responded_at),
  ].filter((t): t is string => t !== null && t !== undefined);
  return ends.length > 0
    ? ends.reduce((a, b) => (Date.parse(b) > Date.parse(a) ? b : a))
    : spec.updated_at;
}

export function rowOf(spec: Spec, detail: SpecDetailResponse | null): Row {
  const row = emptyRow(spec);
  const tasks: Task[] = detail ? detail.tasks || [] : [];
  row.total = tasks.length;
  row.done = tasks.filter((t) => DONE_STATUSES.has(t.status)).length;

  // Rule 1 — a gate is waiting for a human. Whatever `status` says, a
  // gate the detail lists as open is taken as it comes: the server owns
  // the lifecycle, and showing a stale "open" is better than hiding it.
  const gates: Gate[] = detail ? detail.open_gates || [] : [];
  if (gates.length > 0) {
    const sorted = gates
      .slice()
      .sort((a, b) => a.created_at.localeCompare(b.created_at));
    row.state = "waiting";
    row.step = gateLabel(sorted[0].gate_type);
    row.since = sorted[0].created_at;
    row.gateIds = sorted.map((g) => g.id);
    return row;
  }

  // Rule 2 — a task is actually running; with several, the last to start.
  const running = tasks.filter((t) => RUNNING_STATUSES.has(t.status));
  if (running.length > 0) {
    const pick = running
      .slice()
      .sort((a, b) => (a.started_at || "").localeCompare(b.started_at || ""))[
      running.length - 1
      ];
    row.state = "running";
    row.step =
      pick.retry_count > 0
        ? `${capitalise(pick.role)}, attempt ${pick.retry_count + 1}`
        : capitalise(pick.role);
    row.agent = pick.agent;
    row.since = pick.started_at;
    return row;
  }

  // Rule 3 — before the detail has arrived, the spec's own status says
  // whether it waits on a human. Once the detail is there it has no open gate
  // (rule 1), so the answer was given and the pipeline has yet to act on it.
  if (detail === null && spec.status === "plan_review") {
    row.state = "waiting";
    row.step = "Plan approval";
    row.since = spec.updated_at;
    return row;
  }
  if (detail === null && spec.status === "needs_clarification") {
    row.state = "waiting";
    row.step = "Clarification";
    row.since = spec.updated_at;
    return row;
  }

  // Rule 4 — queued for a plan.
  if (spec.status === "pending_plan") {
    row.state = "queued";
    row.step = "Planning";
    row.since = spec.created_at;
    return row;
  }

  // Rule 5.
  if (detail) row.since = lastEnd(spec, detail);
  return row;
}

export function rowsOf(
  specs: Spec[],
  details: Record<string, SpecDetailResponse>,
): Row[] {
  return specs
    .filter((s) => !isTerminalStatus(s.status))
    .map((s) => rowOf(s, details[s.id] || null))
    .sort((a, b) => {
      const rank = STATE_RANK[a.state] - STATE_RANK[b.state];
      if (rank !== 0) return rank;
      if (a.since === null && b.since === null) return a.id.localeCompare(b.id);
      if (a.since === null) return 1;
      if (b.since === null) return -1;
      const byTime = a.since.localeCompare(b.since);
      if (byTime !== 0) return byTime;
      return a.id.localeCompare(b.id);
    });
}

export function summaryOf(rows: Row[]): string {
  if (rows.length === 0) return "Nothing in flight";
  const parts: string[] = [];
  const waiting = rows.filter((r) => r.state === "waiting").length;
  const running = rows.filter((r) => r.state === "running").length;
  const queued = rows.filter((r) => r.state === "queued").length;
  if (waiting > 0) parts.push(`${waiting} waiting for you`);
  if (running > 0) parts.push(`${running} running`);
  if (queued > 0) parts.push(`${queued} queued`);
  return parts.join(", ");
}

export function keepSelected(rows: Row[], selected: string | null): string | null {
  if (selected === null) return null;
  return rows.some((r) => r.id === selected) ? selected : null;
}

export function elapsed(since: string | null, nowMs: number): string {
  if (since === null) return "";
  const thenMs = Date.parse(since);
  if (Number.isNaN(thenMs)) return "";
  const delta = nowMs - thenMs;
  if (delta <= 0) return "0s";

  const totalSeconds = Math.floor(delta / 1000);
  if (totalSeconds < 60) return `${totalSeconds}s`;

  const totalMinutes = Math.floor(delta / 60000);
  if (totalMinutes < 60) return `${totalMinutes}m`;

  const totalHours = Math.floor(delta / 3600000);
  if (totalHours < 24) {
    const minutes = Math.floor((delta % 3600000) / 60000);
    return `${totalHours}h ${String(minutes).padStart(2, "0")}m`;
  }

  const days = Math.floor(delta / 86400000);
  const hours = Math.floor((delta % 86400000) / 3600000);
  return `${days}d ${hours}h`;
}

export function splitModels(models: ModelInfo[]): {
  inUse: ModelInfo[];
  evalOnly: ModelInfo[];
} {
  const inUse: ModelInfo[] = [];
  const evalOnly: ModelInfo[] = [];
  for (const model of models) {
    const description = model.description;
    if (typeof description === "string" && description.includes("eval-only")) {
      evalOnly.push(model);
    } else {
      inUse.push(model);
    }
  }
  return { inUse, evalOnly };
}

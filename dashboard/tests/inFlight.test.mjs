import { test } from "node:test";
import assert from "node:assert/strict";

import {
  rowOf,
  rowsOf,
  summaryOf,
  keepSelected,
  elapsed,
  splitModels,
} from "../src/components/inFlight.ts";

const mkSpec = (over = {}) => ({
  id: "s1",
  title: "t",
  source_md_path: "",
  normalized_yaml: null,
  status: "executing",
  jira_epic_key: null,
  created_at: "c",
  updated_at: "u",
  ...over,
});

const mkTask = (over = {}) => ({
  id: "t1",
  spec_id: "s1",
  parent_id: null,
  agent: "a",
  role: "implementer",
  title: "x",
  description: null,
  status: "running",
  execution_target: null,
  jira_issue_key: null,
  started_at: null,
  completed_at: null,
  retry_count: 0,
  created_at: "c",
  updated_at: "u",
  ...over,
});

const mkGate = (over = {}) => ({
  id: "g1",
  spec_id: "s1",
  task_id: null,
  gate_type: "plan_approval",
  prompt_md: "",
  status: "open",
  reviewer_decision: null,
  reviewer_notes: null,
  responded_by_kind: null,
  responded_by_name: null,
  jira_issue_key: null,
  created_at: "2025-06-01T08:00:00Z",
  responded_at: null,
  ...over,
});

const mkDetail = (over = {}) => ({
  spec: mkSpec(),
  open_gates: [],
  tasks: [],
  task_count: 0,
  recent_events: [],
  ...over,
});

const mkRow = (state) => ({
  id: state,
  title: "",
  state,
  step: "",
  agent: null,
  since: null,
  gateIds: [],
  done: 0,
  total: 0,
});

// T1 — open gates win over a running task.
test("T1 open gates give a waiting row for the older gate", () => {
  const spec = mkSpec();
  const detail = mkDetail({
    spec,
    open_gates: [
      mkGate({ id: "gA", gate_type: "plan_approval", created_at: "2025-06-01T08:00:00Z" }),
      mkGate({ id: "gB", gate_type: "code_review", created_at: "2025-06-01T09:00:00Z" }),
    ],
    tasks: [mkTask({ status: "running", started_at: "2025-06-01T07:00:00Z" })],
    task_count: 1,
  });
  const row = rowOf(spec, detail);
  assert.equal(row.state, "waiting");
  assert.equal(row.step, "Plan approval");
  assert.equal(row.since, "2025-06-01T08:00:00Z");
  assert.deepEqual(row.gateIds, ["gA", "gB"]);
});

// T2 — a running task's step names the role and any retry.
test("T2a running task without retries", () => {
  const spec = mkSpec();
  const detail = mkDetail({
    spec,
    tasks: [mkTask({ agent: "glimmer_implementer", started_at: "2025-06-01T10:00:00Z", retry_count: 0 })],
    task_count: 1,
  });
  const row = rowOf(spec, detail);
  assert.equal(row.state, "running");
  assert.equal(row.step, "Implementer");
  assert.equal(row.agent, "glimmer_implementer");
  assert.equal(row.since, "2025-06-01T10:00:00Z");
});

test("T2b running task with one retry", () => {
  const spec = mkSpec();
  const detail = mkDetail({
    spec,
    tasks: [mkTask({ agent: "glimmer_implementer", started_at: "2025-06-01T10:00:00Z", retry_count: 1 })],
    task_count: 1,
  });
  const row = rowOf(spec, detail);
  assert.equal(row.step, "Implementer, attempt 2");
  assert.equal(row.agent, "glimmer_implementer");
  assert.equal(row.since, "2025-06-01T10:00:00Z");
});

// T3 — statuses without a detail.
test("T3 status-only rows", () => {
  const planReview = rowOf(mkSpec({ status: "plan_review", updated_at: "2025-06-01T12:00:00Z" }), null);
  assert.equal(planReview.state, "waiting");
  assert.equal(planReview.step, "Plan approval");
  assert.equal(planReview.since, "2025-06-01T12:00:00Z");

  const clarification = rowOf(mkSpec({ status: "needs_clarification", updated_at: "2025-06-01T12:00:00Z" }), null);
  assert.equal(clarification.state, "waiting");
  assert.equal(clarification.step, "Clarification");

  const planning = rowOf(mkSpec({ status: "pending_plan", created_at: "2025-06-01T09:00:00Z" }), null);
  assert.equal(planning.state, "queued");
  assert.equal(planning.step, "Planning");
  assert.equal(planning.since, "2025-06-01T09:00:00Z");

  const between = rowOf(mkSpec({ status: "executing", updated_at: "2025-06-01T14:00:00Z" }), null);
  assert.equal(between.state, "running");
  assert.equal(between.step, "Between steps");
  assert.equal(between.since, "2025-06-01T14:00:00Z");
});

// T4 — an unknown gate type falls back to its underscores as spaces.
test("T4 unknown gate type", () => {
  const spec = mkSpec();
  const detail = mkDetail({ spec, open_gates: [mkGate({ gate_type: "foo_bar" })] });
  assert.equal(rowOf(spec, detail).step, "foo bar");
});

// T5 — task counting.
test("T5 done and total counts", () => {
  const spec = mkSpec();
  const detail = mkDetail({
    spec,
    tasks: [
      mkTask({ id: "a", status: "done" }),
      mkTask({ id: "b", status: "skipped" }),
      mkTask({ id: "c", status: "running" }),
      mkTask({ id: "d", status: "pending" }),
    ],
    task_count: 4,
  });
  const row = rowOf(spec, detail);
  assert.equal(row.done, 2);
  assert.equal(row.total, 4);
});

// T6 — filtering and a stable order.
test("T6 rowsOf excludes terminal specs and orders stably", () => {
  const specs = [
    mkSpec({ id: "b", status: "failed" }),
    mkSpec({ id: "w1", title: "W1", status: "plan_review", updated_at: "2025-06-01T08:00:00Z" }),
    mkSpec({ id: "q1", title: "Q1", status: "pending_plan", created_at: "2025-06-01T07:00:00Z" }),
    mkSpec({ id: "r1", title: "R1", status: "executing", updated_at: "2025-06-01T09:00:00Z" }),
    mkSpec({ id: "c1", status: "done" }),
    mkSpec({ id: "x1", status: "cancelled" }),
  ];
  const rows = rowsOf(specs, {});
  assert.equal(rows.length, 3);
  assert.equal(rows[0].state, "waiting");
  assert.equal(rows[1].state, "running");
  assert.equal(rows[2].state, "queued");
  const forward = rows.map((r) => r.id).join(",");
  const reversed = rowsOf(specs.slice().reverse(), {});
  assert.equal(reversed.map((r) => r.id).join(","), forward);
});

// T7 — the summary line.
test("T7 summaryOf", () => {
  const rows = [
    mkRow("waiting"), mkRow("waiting"),
    mkRow("running"), mkRow("running"), mkRow("running"),
    mkRow("queued"),
  ];
  assert.equal(summaryOf(rows), "2 waiting for you, 3 running, 1 queued");
  assert.equal(summaryOf([mkRow("running")]), "1 running");
  assert.equal(summaryOf([]), "Nothing in flight");
});

// T8 — retention of the open row.
test("T8 keepSelected", () => {
  assert.equal(keepSelected([mkRow("waiting")], "waiting"), "waiting");
  assert.equal(keepSelected([mkRow("waiting")], "gone"), null);
  assert.equal(keepSelected([], null), null);
});

// T9 — elapsed formatting.
test("T9 elapsed", () => {
  assert.equal(elapsed("2025-06-14T10:00:45Z", Date.parse("2025-06-14T10:01:30Z")), "45s");
  assert.equal(elapsed("2025-06-14T09:49:30Z", Date.parse("2025-06-14T10:01:30Z")), "12m");
  assert.equal(elapsed("2025-06-14T06:56:30Z", Date.parse("2025-06-14T10:01:30Z")), "3h 05m");
  assert.equal(elapsed("2025-06-12T06:01:30Z", Date.parse("2025-06-14T10:01:30Z")), "2d 4h");
  assert.equal(elapsed("2025-06-14T10:02:00Z", Date.parse("2025-06-14T10:01:00Z")), "0s");
  assert.equal(elapsed(null, 0), "");
  assert.equal(elapsed("not a time", 0), "");
});

// T10 — model split.
test("T10 splitModels", () => {
  const models = [
    { id: "m1", object: "model", description: "eval-only baseline" },
    { id: "m2", object: "model" },
    { id: "m3", object: "model", description: "production model" },
  ];
  const { inUse, evalOnly } = splitModels(models);
  assert.equal(inUse.map((m) => m.id).join(","), "m2,m3");
  assert.equal(evalOnly.map((m) => m.id).join(","), "m1");
});

test("between two steps, the time counts from the last end", () => {
  const detail = mkDetail({
    tasks: [
      mkTask({ status: "done", completed_at: "2025-06-01T09:00:00Z" }),
      mkTask({ id: "t2", status: "pending" }),
    ],
    all_gates: [mkGate({ responded_at: "2025-06-01T09:30:00Z" })],
  });
  const row = rowOf(mkSpec({ updated_at: "2025-06-01T08:00:00Z" }), detail);
  assert.equal(row.step, "Between steps");
  assert.equal(row.since, "2025-06-01T09:30:00Z");
});

test("a gate that was answered no longer waits for anybody", () => {
  for (const status of ["plan_review", "needs_clarification"]) {
    const row = rowOf(mkSpec({ status }), mkDetail({}));
    assert.equal(row.state, "running");
    assert.equal(row.step, "Between steps");
  }
});

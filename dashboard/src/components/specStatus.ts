// Shared spec-status presentation helpers.
//
// The status → badge mapping used to be copy-pasted in SpecsTable and
// SpecDetail; CurrentExecutionCard made it three. Both copies also
// predated the `done`/`cancelled` statuses the orchestrator actually
// writes, so finished specs fell through to the yellow `badge-pending`.

const STATUS_BADGE_CLASS: Record<string, string> = {
  pending_plan: "badge-pending",
  needs_clarification: "badge-needs-clarification",
  plan_review: "badge-plan-review",
  executing: "badge-executing",
  done: "badge-completed",
  completed: "badge-completed",
  failed: "badge-failed",
  cancelled: "badge-rejected",
  archived: "badge-pending",
};

export function specStatusBadgeClass(status: string): string {
  return STATUS_BADGE_CLASS[status] || "badge-pending";
}

// Statuses meaning the pipeline is finished with the spec. Everything
// else is still live. `completed` and `done` coexist because the server
// has written both over the life of the DB.
const TERMINAL_STATUSES = new Set([
  "done",
  "completed",
  "failed",
  "cancelled",
  "archived",
]);

export function isTerminalStatus(status: string): boolean {
  return TERMINAL_STATUSES.has(status);
}

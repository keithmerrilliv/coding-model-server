// Overview card: every spec in flight (DEV-1222).
//
// The orchestrator runs several specs at once now — some running, some
// waiting on a human at a gate, some queued — so a single "current"
// spec is no longer the truth: the card used to show whichever was
// updated last and jump between them. Every live spec gets a row, the
// rows are ordered so they do not move on a refresh, and one row can be
// opened to see its execution graph.
//
// One request per live spec rather than a new server endpoint: the list
// is small and there are rarely more than ten specs in flight, so this
// stays frontend-only.

import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { fetchSpecDetail, fetchSpecs } from "../api/client";
import { isTerminalStatus } from "./specStatus";
import { elapsed, keepSelected, rowsOf, summaryOf } from "./inFlight";
import type { StepState } from "./inFlight";
import type { Spec, SpecDetailResponse } from "../types/api";
import ExecutionDag from "./ExecutionDag";

// Matches HealthCard and SpecDetail.
const POLL_MS = 10000;
// Elapsed times tick once a second so they stay honest between polls.
const TICK_MS = 1000;

const STATE_BADGE_CLASS: Record<StepState, string> = {
  waiting: "badge-needs-clarification",
  running: "badge-executing",
  queued: "badge-pending",
};

const STATE_LABEL: Record<StepState, string> = {
  waiting: "waiting for you",
  running: "running",
  queued: "queued",
};

const CurrentExecutionCard: React.FC = () => {
  const [specs, setSpecs] = useState<Spec[]>([]);
  const [details, setDetails] = useState<Record<string, SpecDetailResponse>>({});
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    let cancelled = false;

    const poll = async () => {
      const listRes = await fetchSpecs();
      if (cancelled) return;

      if (listRes.error) {
        // Show the error but keep the rows that are still known. Without any,
        // the error stands alone: nothing is known about what is in flight.
        setError(listRes.error);
        return;
      }

      const live = (listRes.data || []).filter((s) => !isTerminalStatus(s.status));
      setSpecs(live);
      setError(null);

      const detailRes = await Promise.all(
        live.map((s) => fetchSpecDetail(s.id)),
      );
      if (cancelled) return;

      setDetails((prev) => {
        const next: Record<string, SpecDetailResponse> = {};
        live.forEach((s, i) => {
          // A detail that fails to load leaves the last good one in
          // place; a spec no longer live is simply not carried over.
          const res = detailRes[i];
          const fresh = res.error ? undefined : res.data;
          next[s.id] = fresh || prev[s.id];
        });
        return next;
      });
      setLoaded(true);
    };

    // First round at once, then every 10s.
    poll();
    const interval = setInterval(poll, POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, []);

  useEffect(() => {
    const clock = setInterval(() => setNowMs(Date.now()), TICK_MS);
    return () => clearInterval(clock);
  }, []);

  const rows = rowsOf(specs, details);
  const openId = keepSelected(rows, selected);

  return (
    <div className="card">
      <div className="current-execution-header">
        <h2>In flight</h2>
        {loaded && <span className="in-flight-summary">{summaryOf(rows)}</span>}
      </div>

      {error && <div className="api-error">{error}</div>}

      {rows.length === 0 ? (
        (loaded || !error) && <p>{loaded ? "No spec is in flight." : "Loading…"}</p>
      ) : (
        <div className="in-flight-list">
          {rows.map((row) => {
            const open = row.id === openId;
            const detail = details[row.id];
            return (
              <div key={row.id} className="in-flight-item">
                <button
                  type="button"
                  className={`in-flight-row in-flight-row-${row.state}`}
                  aria-expanded={open}
                  onClick={() => setSelected(open ? null : row.id)}
                >
                  <span className={`badge ${STATE_BADGE_CLASS[row.state]}`}>
                    {STATE_LABEL[row.state]}
                  </span>
                  <span className="in-flight-title">{row.title}</span>
                  <span className="in-flight-step">
                    {row.agent ? `${row.step} · ${row.agent}` : row.step}
                  </span>
                  {row.total > 0 && (
                    <span className="in-flight-progress">
                      {row.done} of {row.total} steps
                    </span>
                  )}
                  <span className="in-flight-time">
                    {elapsed(row.since, nowMs)}
                  </span>
                </button>

                {open && (
                  <div className="in-flight-detail">
                    <Link
                      to={`/specs/${row.id}`}
                      className="in-flight-detail-link"
                    >
                      {row.state === "waiting" ? "Open to answer" : "Open spec"}
                    </Link>
                    {detail ? (
                      <ExecutionDag detail={detail} />
                    ) : (
                      <p>Loading execution graph…</p>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};

export default CurrentExecutionCard;

#!/usr/bin/env python3
"""Auto-approve every PENDING review gate for a spec, in a polling loop.

Used to drive the autonomous pipeline through to terminal status without
human intervention — retries are still exercised via test failures, not gate
rejections.

Exits when the spec reaches a terminal status (done / failed / cancelled).

A park (an infrastructure or configuration gate, DEV-629 / DEV-1115) is
approved at most once per task. When the same task parks again, the fault
came back after a re-run and approving would only start the cycle over, so
the gate is left open for a person (gate notifications, DEV-1116, reach the
phone) and the script exits with code 3 (DEV-1131).

This bypasses the human gates the whole design rests on, so it refuses to run
unless CODING_MODEL_ALLOW_AUTO_APPROVE=1 is set for the invocation (DEV-836).
Use it for test drives only, never against a spec whose output will ship.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

HOST = os.getenv("CODING_MODEL_SERVER_IP", "127.0.0.1")
PORT = int(os.getenv("CODING_MODEL_SERVER_PORT", "5000"))
# The script key, never the admin key: the server takes a script's answer only
# from a caller that signs in as one (DEV-1052).
KEY = os.getenv("SCRIPT_API_KEY", "")

TERMINAL_STATES = {"done", "failed", "cancelled"}

# DEV-1131: how outcome._park and planning._planner_no_verdict title a park.
PARK_HEADINGS = ("## Infrastructure gate", "## Configuration gate")
EXIT_REPEAT_PARK = 3


def park_key(gate: dict) -> str | None:
    """The task a park gate holds, or None when the gate is not a park.
    A planner park has no task; it is keyed as the spec's planner."""
    if gate.get("gate_type") != "clarification":
        return None
    if not (gate.get("prompt_md") or "").lstrip().startswith(PARK_HEADINGS):
        return None
    return gate.get("task_id") or "planner"


def _base() -> str:
    return f"http://{HOST}:{PORT}"


def _headers() -> dict:
    h = {"Content-Type": "application/json"}
    if KEY:
        h["X-Admin-Key"] = KEY
    return h


def _get(path: str):
    r = requests.get(f"{_base()}{path}", headers=_headers(), timeout=15)
    r.raise_for_status()
    return r.json()


def _post(path: str, body: dict):
    r = requests.post(f"{_base()}{path}", json=body, headers=_headers(), timeout=15)
    r.raise_for_status()
    return r.json()


def _spec_status(spec_id: str) -> str:
    data = _get(f"/v1/autonomous/specs/{spec_id}")
    return data["spec"]["status"]


def _open_gates(spec_id: str) -> list[dict]:
    return _get(f"/v1/autonomous/gates?spec_id={spec_id}")


def _policy_note(gate: dict) -> str:
    """What the gate policy would have done with this gate (DEV-980), so
    each run shows how much of this script's work a written rule now covers."""
    try:
        view = _get(f"/v1/autonomous/gates/{gate['id']}/policy")
    except requests.RequestException as e:
        return f"policy view unavailable ({e})"
    if view["covered"]:
        return f"the gate policy covers this gate (rule {view['rule']}, {view['why']})"
    return f"the gate policy would leave it with a person: {view['why']}"


def _approve(gate_id: str, notes: str = "auto-approved by test runner"):
    return _post(f"/v1/autonomous/gates/{gate_id}/respond",
                 {"decision": "approved", "notes": notes,
                  "responded_by": {"kind": "script", "name": "auto_approve_gates.py"}})


def main() -> int:
    parser = argparse.ArgumentParser(prog="auto_approve_gates")
    parser.add_argument("spec_id")
    parser.add_argument("--interval", type=float, default=15.0,
                        help="seconds between polls (default 15)")
    parser.add_argument("--max-minutes", type=float, default=90.0,
                        help="hard timeout in minutes (default 90)")
    args = parser.parse_args()

    if os.getenv("CODING_MODEL_ALLOW_AUTO_APPROVE") != "1":
        print("[auto-approve] REFUSED: this approves every gate without a human. "
              "Set CODING_MODEL_ALLOW_AUTO_APPROVE=1 for this invocation if that "
              "is really what you want.", file=sys.stderr)
        return 2

    if not KEY and os.getenv("CODING_MODEL_ALLOW_UNAUTH", "").lower() not in ("1", "true", "yes"):
        print("[auto-approve] SCRIPT_API_KEY is not set. Write one with "
              "scripts/add_script_key.sh and restart the server; the admin key "
              "is not used instead.", file=sys.stderr)
        return 2

    deadline = time.time() + args.max_minutes * 60
    seen_gates: set[str] = set()
    parked: set[str] = set()   # DEV-1131: park keys approved once already
    last_status: str | None = None

    print(f"[auto-approve] watching spec={args.spec_id} "
          f"(interval={args.interval}s, max={args.max_minutes}min)",
          flush=True)

    while time.time() < deadline:
        try:
            status = _spec_status(args.spec_id)
        except requests.RequestException as e:
            print(f"[auto-approve] status fetch failed: {e}", flush=True)
            time.sleep(args.interval)
            continue

        if status != last_status:
            print(f"[auto-approve] status: {status}", flush=True)
            last_status = status

        if status in TERMINAL_STATES:
            print(f"[auto-approve] terminal status reached: {status}",
                  flush=True)
            return 0 if status == "done" else 1

        try:
            gates = _open_gates(args.spec_id)
        except requests.RequestException as e:
            print(f"[auto-approve] gates fetch failed: {e}", flush=True)
            time.sleep(args.interval)
            continue

        for g in gates:
            gid = g["id"]
            if gid in seen_gates:
                continue
            seen_gates.add(gid)
            key = park_key(g)
            if key is not None and key in parked:
                print(f"[auto-approve] LEFT gate {gid}: {key} parked again after "
                      f"its last park was approved, so the fault survived a "
                      f"re-run. A person has to decide; exiting (DEV-1131).",
                      flush=True)
                return EXIT_REPEAT_PARK
            # Asked before approving: afterwards the gate is no longer pending
            # and the view would describe a decided gate.
            note = _policy_note(g)
            try:
                _approve(gid)
                print(f"[auto-approve] APPROVED gate {gid} ({g['gate_type']}); {note}",
                      flush=True)
                if key is not None:
                    parked.add(key)
            except requests.RequestException as e:
                print(f"[auto-approve] approve {gid} failed: {e}", flush=True)
                seen_gates.discard(gid)

        time.sleep(args.interval)

    print(f"[auto-approve] HARD TIMEOUT after {args.max_minutes}min "
          f"(last status={last_status})", flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())

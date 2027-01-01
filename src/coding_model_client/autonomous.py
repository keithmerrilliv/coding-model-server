"""coding-model-autonomous CLI — submit specs and respond to review gates.

Thin client over the /v1/autonomous/* endpoints. The coding-model-server hosts the
SQLite task store and the orchestrator daemon does the actual work; this CLI
just talks HTTP and renders results.

Subcommands:
  submit <spec.md>            Upload a markdown spec, print the new spec_id
  status [<spec_id>]          List recent specs, or details for one
  gates [--spec <spec_id>]    List open review gates
  review <gate_id> ...        Approve or reject a gate
  events <spec_id>            Tail the event log for a spec
  redeliver <spec_id>         Deliver a DONE spec's artifacts again
  logs <spec_id>              Alias for `events`
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import sys
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


# ── Server config (mirrors coding_model_client/config.py conventions) ────────────────

def _base_url() -> str:
    ip = os.getenv("CODING_MODEL_SERVER_IP", "127.0.0.1")
    port = os.getenv("CODING_MODEL_SERVER_PORT", "5000")
    return f"http://{ip}:{port}"


def _headers() -> dict:
    h = {"Content-Type": "application/json"}
    key = os.getenv("ADMIN_API_KEY", "")
    if key:
        h["X-Admin-Key"] = key
    return h


def _die(msg: str, code: int = 1) -> "None":
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def _request(method: str, path: str, **kwargs) -> dict | list:
    url = f"{_base_url()}{path}"
    try:
        resp = requests.request(method, url, headers=_headers(), timeout=30, **kwargs)
    except requests.RequestException as e:
        _die(f"server unreachable at {url}: {e}")
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except Exception:
            detail = resp.text
        _die(f"{resp.status_code} {detail}")
    return resp.json()


# ── ANSI helpers (subset of coding_model_client.config.COLORS) ───────────────────────

class _C:
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    CYAN = "\033[36m"
    BLUE = "\033[34m"
    END = "\033[0m"


def _color(text: str, color: str) -> str:
    return f"{color}{text}{_C.END}" if sys.stdout.isatty() else text


# ── Subcommand handlers ──────────────────────────────────────────────────────

def cmd_submit(args: argparse.Namespace) -> int:
    path = Path(args.spec).expanduser()
    if not path.exists():
        _die(f"spec file not found: {path}")
    markdown = path.read_text()
    if not markdown.strip():
        _die(f"spec file is empty: {path}")

    body = {"markdown": markdown}
    if args.title:
        body["title"] = args.title

    resp = _request("POST", "/v1/autonomous/specs", json=body)
    print(_color(f"✓ spec submitted: {resp['spec_id']}", _C.GREEN))
    print(f"  title:  {resp['title']}")
    print(f"  status: {resp['status']}")
    print()
    print(_color("next steps:", _C.BOLD))
    print(f"  coding-model-autonomous status {resp['spec_id']}")
    print(f"  coding-model-autonomous gates --spec {resp['spec_id']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    if args.spec_id:
        return _status_one(args.spec_id)
    return _status_list(limit=args.limit)


def _status_list(limit: int = 50) -> int:
    specs = _request("GET", f"/v1/autonomous/specs?limit={limit}")
    if not specs:
        print(_color("(no specs yet)", _C.DIM))
        return 0
    print(_color(f"{'SPEC ID':14}  {'STATUS':22}  {'CREATED':20}  TITLE", _C.BOLD))
    for s in specs:
        status_color = _status_color(s["status"])
        created = s["created_at"][:19].replace("T", " ")
        print(f"{s['id']:14}  "
              f"{_color(s['status'].ljust(22), status_color)}  "
              f"{created:20}  "
              f"{s['title']}")
    return 0


def _status_one(spec_id: str) -> int:
    summary = _request("GET", f"/v1/autonomous/specs/{spec_id}")
    spec = summary["spec"]
    print(_color(f"# {spec['title']}", _C.BOLD))
    print(f"spec_id:    {spec['id']}")
    print(f"status:     {_color(spec['status'], _status_color(spec['status']))}")
    print(f"created:    {spec['created_at']}")
    print(f"updated:    {spec['updated_at']}")
    print(f"tasks:      {summary['task_count']}")
    if spec.get("normalized_yaml"):
        print()
        print(_color("plan.yaml:", _C.CYAN))
        for line in spec["normalized_yaml"].splitlines():
            print(f"  {line}")
    open_gates = summary["open_gates"]
    if open_gates:
        print()
        print(_color(f"open gates ({len(open_gates)}):", _C.YELLOW))
        for g in open_gates:
            print(f"  {g['id']}  {g['gate_type']}")
            print(f"    coding-model-autonomous review {g['id']} --approve")
    answered = [g for g in summary.get("all_gates") or [] if g.get("reviewer_decision")]
    if answered:
        print()
        print(_color(f"answered gates ({len(answered)}):", _C.DIM))
        for g in answered:
            by = (f"{g.get('responded_by_kind')}:{g.get('responded_by_name')}"
                  if g.get("responded_by_kind") else "not recorded")
            when = (g.get("responded_at") or "")[:19].replace("T", " ")
            print(f"  {g['id']}  {g['gate_type']:18} {g['reviewer_decision']:9} {when}  by {by}")
    events = summary["recent_events"]
    if events:
        print()
        print(_color("recent events:", _C.DIM))
        for e in events[:10]:
            ts = e["created_at"][11:19]
            print(f"  {ts}  {e['kind']}")
    return 0


def cmd_gates(args: argparse.Namespace) -> int:
    qs = f"?spec_id={args.spec}" if args.spec else ""
    gates = _request("GET", f"/v1/autonomous/gates{qs}")
    if not gates:
        print(_color("(no open gates)", _C.DIM))
        return 0
    for g in gates:
        print(_color(f"━━ gate {g['id']} ━━", _C.BOLD))
        print(f"spec:       {g['spec_id']}")
        print(f"type:       {g['gate_type']}")
        print(f"created:    {g['created_at']}")
        print()
        print(g["prompt_md"])
        print()
        print(_color("respond with:", _C.CYAN))
        print(f"  coding-model-autonomous review {g['id']} --approve")
        print(f"  coding-model-autonomous review {g['id']} --reject --notes 'why'")
        print()
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    if args.approve and args.reject:
        _die("--approve and --reject are mutually exclusive")
    if not (args.approve or args.reject):
        _die("must specify --approve or --reject")
    decision = "approved" if args.approve else "rejected"
    # Who answered (DEV-977): a person at the CLI unless told otherwise; a
    # coding-agent session passes --as session. A script signs in with a key of
    # its own and does not come through here (DEV-1052).
    by_name = args.by_name or f"{getpass.getuser()}@{socket.gethostname()}"
    body = {"decision": decision,
            "responded_by": {"kind": args.by_kind, "name": by_name}}
    if args.notes:
        body["notes"] = args.notes
    resp = _request("POST", f"/v1/autonomous/gates/{args.gate_id}/respond", json=body)
    color = _C.GREEN if decision == "approved" else _C.YELLOW
    print(_color(f"✓ gate {resp['id']} {decision} by {args.by_kind}:{by_name}", color))
    if args.notes:
        print(f"  notes: {args.notes}")
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    events = _request("GET",
                      f"/v1/autonomous/specs/{args.spec_id}/events?limit={args.limit}")
    if not events:
        print(_color("(no events)", _C.DIM))
        return 0
    for e in events:
        ts = e["created_at"][:19].replace("T", " ")
        kind = e["kind"]
        bits = []
        if e.get("task_id"):
            bits.append(f"task={e['task_id']}")
        if e.get("gate_id"):
            bits.append(f"gate={e['gate_id']}")
        suffix = f"  ({' '.join(bits)})" if bits else ""
        payload_str = ""
        if e.get("payload_json"):
            try:
                payload = json.loads(e["payload_json"])
                payload_str = "  " + _C.DIM + json.dumps(payload) + _C.END
            except json.JSONDecodeError:
                pass
        print(f"{ts}  {kind}{suffix}{payload_str}")
    return 0


def _status_color(status: str) -> str:
    return {
        "pending_plan": _C.DIM,
        "needs_clarification": _C.YELLOW,
        "plan_review": _C.YELLOW,
        "executing": _C.CYAN,
        "done": _C.GREEN,
        "failed": _C.RED,
        "cancelled": _C.DIM,
    }.get(status, _C.END)


# ── Argument parser ──────────────────────────────────────────────────────────

def cmd_cancel(args: argparse.Namespace) -> int:
    body = {"reason": args.reason} if args.reason else {}
    result = _request("POST", f"/v1/autonomous/specs/{args.spec_id}/cancel", json=body)
    print(_color(f"cancelled {result['spec_id']} (was {result['previous_status']})", _C.BOLD))
    if result.get("gates_cancelled"):
        print(f"  gates cancelled: {', '.join(result['gates_cancelled'])}")
    if result.get("tasks_closed"):
        print(f"  tasks closed:    {len(result['tasks_closed'])}")
    if result.get("in_flight"):
        ended = (f"its model request was ended; the {', '.join(result['in_flight'])} pass stops"
                 if result.get("requests_ended") else
                 f"an in-flight {', '.join(result['in_flight'])} pass will finish and be discarded")
        print(_color(f"  {ended}", _C.DIM))
    return 0


def cmd_tier(args: argparse.Namespace) -> int:
    """Show a spec's consequence tier, or raise it (DEV-980)."""
    if not args.tier:
        r = _request("GET", f"/v1/autonomous/specs/{args.spec_id}/tier")
        if not r["tier"]:
            print(_color(f"{args.spec_id}: no tier (planned before tiers existed)", _C.DIM))
            return 0
        print(f"{args.spec_id}: {_color(r['tier'].upper(), _C.BOLD)} — {'; '.join(r['reasons'])}")
        if r.get("computed") and r["computed"] != r["tier"]:
            print(_color(f"  computed by the pipeline: {r['computed']}", _C.DIM))
        return 0
    by_name = args.by_name or f"{getpass.getuser()}@{socket.gethostname()}"
    body = {"tier": args.tier, "responded_by": {"kind": args.by_kind, "name": by_name}}
    if args.reason:
        body["reason"] = args.reason
    r = _request("POST", f"/v1/autonomous/specs/{args.spec_id}/tier", json=body)
    print(_color(f"✓ {r['spec_id']} is now {r['tier'].upper()} "
                 f"(by {args.by_kind}:{by_name})", _C.GREEN))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """List the gates a policy rule approved, or review one (DEV-980)."""
    if args.gate_id:
        if args.agree == args.disagree:
            _die("reviewing a gate needs exactly one of --agree or --disagree")
        by_name = args.by_name or f"{getpass.getuser()}@{socket.gethostname()}"
        body = {"verdict": "agree" if args.agree else "disagree",
                "responded_by": {"kind": args.by_kind, "name": by_name}}
        if args.notes:
            body["notes"] = args.notes
        r = _request("POST", f"/v1/autonomous/gates/{args.gate_id}/audit", json=body)
        print(_color(f"✓ gate {r['gate_id']} reviewed: {r['verdict']}",
                     _C.GREEN if args.agree else _C.YELLOW))
        if r["suspended_tiers"]:
            print(_color(f"  tiers back with a person until the policy version changes: "
                         f"{', '.join(r['suspended_tiers'])}", _C.YELLOW))
        return 0
    r = _request("GET", "/v1/autonomous/policy/answers")
    s = r["summary"]
    print(_color(f"Gate policy version {r['policy_version']} "
                 f"({'answering' if r['enabled'] else 'not answering: switch is off'}); "
                 f"release repositories: {', '.join(r['release_repos']) or 'none'}", _C.BOLD))
    print(f"{s['answers']} policy answers; {s['review_due']} due a review, "
          f"{s['outstanding']} of those outstanding; {s['agree']} agreed, "
          f"{s['disagree']} disagreed")
    if r["suspended_tiers"]:
        print(_color(f"suspended tiers: {', '.join(r['suspended_tiers'])}", _C.YELLOW))
    for a in r["answers"]:
        if args.due and not (a["review_due"] and not a["verdict"]):
            continue
        state = a["verdict"] or ("REVIEW DUE" if a["review_due"] else "not sampled")
        print(f"{a['ordinal']:4}  {a['gate_id']:14}  {a['spec_id']:14}  "
              f"{a['gate_type']:17}  {(a['tier'] or '?'):6}  {a['rule']:24}  {state}")
    return 0


def cmd_ceiling(args: argparse.Namespace) -> int:
    """Show a spec's spend and ceiling, or set the ceiling (DEV-973)."""
    path = f"/v1/autonomous/specs/{args.spec_id}/ceiling"
    if args.tokens is None and args.minutes is None:
        r = _request("GET", path)
    else:
        by_name = args.by_name or f"{getpass.getuser()}@{socket.gethostname()}"
        body = {"responded_by": {"kind": args.by_kind, "name": by_name}}
        if args.tokens is not None:
            body["tokens"] = args.tokens
        if args.minutes is not None:
            body["model_minutes"] = args.minutes
        if args.reason:
            body["reason"] = args.reason
        r = _request("POST", path, json=body)
    s, c = r["spent"], r["ceiling"]
    print(f"{r['spec_id']}: {s['tokens']:,} tokens, {s['model_minutes']:.1f} model minutes, "
          f"{s['calls']} calls")
    if c is None:
        print(_color("  no spend ceiling", _C.DIM))
    else:
        limits = [f"{c['tokens']:,} tokens" if c["tokens"] is not None else None,
                  f"{c['model_minutes']:g} model minutes" if c["model_minutes"] is not None else None]
        print(f"  ceiling: {' or '.join(x for x in limits if x)} ({c['source']})")
    return 0


def cmd_redeliver(args: argparse.Namespace) -> int:
    result = _request("POST", f"/v1/autonomous/specs/{args.spec_id}/redeliver")
    if result["queued"]:
        print(_color(f"redelivery of {result['spec_id']} requested", _C.BOLD))
    else:
        print(_color(f"a delivery of {result['spec_id']} is already owed — "
                     f"not requested twice", _C.BOLD))
    print(_color(f"  the orchestrator delivers on its next tick; the outcome is "
                 f"the `delivery` row in `events {result['spec_id']}` and "
                 f"delivery_report.md in the spec's workspace", _C.DIM))
    return 0


def cmd_swap_reset(args: argparse.Namespace) -> int:
    path = "/v1/admin/swap/reset" + ("?force=true" if args.force else "")
    result = _request("POST", path)
    print(_color(f"swap state reset: cleared {result['active_requests_cleared']} "
                 f"reservation(s), {result['live_proxies']} proxy(ies) were executing"
                 f"{' (forced)' if result.get('forced') else ''}", _C.BOLD))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coding-model-autonomous",
        description="Submit specs and manage autonomous-mode workflows.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("submit", help="upload a markdown spec")
    p.add_argument("spec", help="path to a .md file")
    p.add_argument("--title", help="override the title (defaults to first H1)")
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("status", help="show recent specs or details for one")
    p.add_argument("spec_id", nargs="?", help="optional spec id to show in detail")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("gates", help="list open review gates")
    p.add_argument("--spec", help="filter to one spec id")
    p.set_defaults(func=cmd_gates)

    p = sub.add_parser("review", help="approve or reject a gate")
    p.add_argument("gate_id")
    p.add_argument("--approve", action="store_true")
    p.add_argument("--reject", action="store_true")
    p.add_argument("--notes", help="markdown notes to attach")
    p.add_argument("--as", dest="by_kind", default="human",
                   choices=["human", "session"],
                   help="who is answering (recorded on the gate; default human)")
    p.add_argument("--by", dest="by_name",
                   help="name within that kind (default: user@host)")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("tier", help="show a spec's consequence tier, or raise it")
    p.add_argument("spec_id")
    p.add_argument("tier", nargs="?", choices=["low", "medium", "high"],
                   help="the tier to raise it to (it cannot be lowered)")
    p.add_argument("--reason", help="why, recorded with the tier")
    p.add_argument("--as", dest="by_kind", default="human",
                   choices=["human", "session"])
    p.add_argument("--by", dest="by_name", help="name within that kind (default: user@host)")
    p.set_defaults(func=cmd_tier)

    p = sub.add_parser("audit", help="list gates a policy rule approved, or review one")
    p.add_argument("gate_id", nargs="?", help="a policy-answered gate to review")
    p.add_argument("--agree", action="store_true")
    p.add_argument("--disagree", action="store_true",
                   help="sends that tier back to human answers until the policy changes")
    p.add_argument("--notes", help="what you found")
    p.add_argument("--due", action="store_true", help="list only answers awaiting a review")
    p.add_argument("--as", dest="by_kind", default="human", choices=["human", "session"])
    p.add_argument("--by", dest="by_name", help="name within that kind (default: user@host)")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("ceiling", help="show a spec's spend and ceiling, or set the ceiling")
    p.add_argument("spec_id")
    p.add_argument("--tokens", type=int, help="token ceiling")
    p.add_argument("--minutes", type=float, help="model-minute ceiling")
    p.add_argument("--reason", help="why, recorded with the ceiling")
    p.add_argument("--as", dest="by_kind", default="human",
                   choices=["human", "session"])
    p.add_argument("--by", dest="by_name", help="name within that kind (default: user@host)")
    p.set_defaults(func=cmd_ceiling)

    p = sub.add_parser("events", help="tail the event log for a spec")
    p.add_argument("spec_id")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_events)

    p = sub.add_parser("cancel", help="cancel a running spec (DEV-583)")
    p.add_argument("spec_id")
    p.add_argument("--reason", help="why — recorded on the spec's events and its Jira epic")
    p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("redeliver",
                       help="deliver a DONE spec's artifacts to its pipeline "
                            "branch again")
    p.add_argument("spec_id")
    p.set_defaults(func=cmd_redeliver)

    p = sub.add_parser("swap-reset",
                       help="clear a wedged model swap on the server without a restart")
    p.add_argument("--force", action="store_true",
                   help="reap even while a proxy is executing (you know better)")
    p.set_defaults(func=cmd_swap_reset)

    # `logs` is a friendly alias for `events`
    p = sub.add_parser("logs", help="alias for `events`")
    p.add_argument("spec_id")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_events)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    load_dotenv(ENV_FILE)
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""DEV-924: compare three retrieval queries over the archived specs.

    venv/bin/python scripts/replay_retrieval_queries.py --dry-run
    venv/bin/python scripts/replay_retrieval_queries.py --out compare.json

For every archived spec whose plan language the corpus covers
(``AUTONOMOUS_MEMORY_LANGUAGES``), the retrieval inputs are built three ways
and the memory search endpoint is asked for each:

* **A** today's architect query: the spec title, no filter;
* **B** the title with the framework filter (the gate as first shipped);
* **C** the filter plus what the spec, the design, the code and the compiler
  name: candidate symbols, diagnostic members, and the diagnostic messages as
  further queries.

B and C need a covered framework: one the shown code or the design imports,
or one a compiler-named or new-to-the-code symbol implies by its prefix
(`GCController` implies GameController). An implied framework is marked as
such. A spec with neither prints A alone and is marked as gated off, which is
what the pipeline would do with it. The closing summary lists the specs that
pass the gate on an implied framework alone, so a false opening can be seen.

The inputs come from the archive alone, read-only: ``spec.md``, ``design.md``
and ``plan.yaml``, the files the run was shown (``context.json``), and for the
diagnostics the newest saved build output that holds a located error
(``build_failure.txt``, then ``build_check_output.txt``; the spec directory
first, then ``retry_history/retry_N`` from the highest N down). They are
built by the functions the pipeline calls, so a change to the extraction
changes this comparison with it. What the pipeline's own call would add, a
budget that may drop files from the prompt, is not replayed: every archived
file counts.

Each symbol is printed with the tier it came from, which is its priority:
1 a compiler error named it; 2 the spec or design names it and no shown file
uses it; 3 the spec or design names it and a shown file uses it; 4 only the
shown files use it. Each member is printed with its origin: `error` when a
compiler error faulted it, `spec` when the spec or design writes a call to it.

``--dry-run`` prints the inputs and contacts nothing. Otherwise the admin key
is read from ``ADMIN_API_KEY`` or the repository ``.env``, as
``scraping/refresh_apple_docs.sh`` does; it is never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

ARCHIVE_SPECS = REPO / "var" / "tasks_db" / "specs"
_BUILD_OUTPUTS = ("build_failure.txt", "build_check_output.txt")
VARIANTS = ("A", "B", "C")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _numbered_retries(history: Path) -> list[Path]:
    """``retry_N`` directories, highest N first."""
    found = []
    for sub in history.iterdir() if history.is_dir() else ():
        if sub.is_dir() and sub.name.startswith("retry_"):
            try:
                found.append((int(sub.name.split("_", 1)[1]), sub))
            except ValueError:
                continue
    return [sub for _, sub in sorted(found, reverse=True)]


def plan_language(spec_dir: Path) -> "str | None":
    import yaml
    try:
        plan = yaml.safe_load(_read(spec_dir / "plan.yaml")) or {}
    except yaml.YAMLError:
        return None
    language = plan.get("language") if isinstance(plan, dict) else None
    return str(language) if language else None


def shown_files(spec_dir: Path, retries: list[Path]) -> dict[str, str]:
    """The files the newest archived context served, editable and protected."""
    for holder in (spec_dir, *retries):
        context = holder / "context.json"
        if not context.is_file():
            continue
        try:
            data = json.loads(_read(context))
        except json.JSONDecodeError:
            continue
        files = {**(data.get("editable") or {}), **(data.get("protected") or {})}
        if files:
            return {p: c for p, c in files.items() if isinstance(c, str)}
    return {}


def last_build_feedback(spec_dir: Path, retries: list[Path]) -> tuple[str, str]:
    """(text, where it came from) of the newest build output with a located
    error, or ("", "")."""
    from coding_model_autonomous import diagnostics
    for holder in (spec_dir, *retries):
        for name in _BUILD_OUTPUTS:
            text = _read(holder / name)
            if text and diagnostics.attributed_diagnostics(text):
                return text, str((holder / name).relative_to(spec_dir))
    return "", ""


def spec_inputs(spec_dir: Path) -> "dict | None":
    """The three request bodies for one archived spec, or None when its plan
    language is not one the corpus covers."""
    from coding_model_autonomous import settings
    from coding_model_autonomous.messages import spec_memory_query
    from coding_model_autonomous.retrieval_terms import retrieval_terms

    language = settings.normalize_language(plan_language(spec_dir))
    if not language or language not in settings.AUTONOMOUS_MEMORY_LANGUAGES:
        return None
    retries = _numbered_retries(spec_dir / "retry_history")
    design = _read(spec_dir / "design.md") or next(
        (text for text in (_read(r / "design.md") for r in retries) if text), "")
    sources = list(shown_files(spec_dir, retries).values())
    feedback, feedback_from = last_build_feedback(spec_dir, retries)
    spec_md = _read(spec_dir / "spec.md")
    title = spec_memory_query(spec_md)
    terms = retrieval_terms(sources, design=design, spec=spec_md,
                            feedback=feedback)
    frameworks = terms.frameworks

    requests_by_variant = {"A": {"query": title, "frameworks": []}}
    if frameworks:
        requests_by_variant["B"] = {"query": title, "frameworks": frameworks}
        requests_by_variant["C"] = {
            "query": title, "frameworks": frameworks,
            "symbols": terms.symbols, "members": terms.members,
            "queries": terms.queries}
    return {
        "spec_id": spec_dir.name,
        "language": language,
        "title": title,
        "frameworks": frameworks,
        "implied_frameworks": terms.implied,
        "symbols": terms.symbols,
        "tiers": terms.tiers,
        "members": terms.members,
        "member_origins": terms.member_origins,
        "queries": terms.queries,
        "feedback_from": feedback_from or None,
        "files_shown": len(sources),
        "has_design": bool(design),
        "requests": requests_by_variant,
    }


def admin_key() -> str:
    """From the environment, else the repository .env. Never logged."""
    key = os.environ.get("ADMIN_API_KEY", "")
    if key:
        return key
    for line in _read(REPO / ".env").splitlines():
        if line.startswith("ADMIN_API_KEY="):
            return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def search(session, url: str, body: dict) -> dict:
    """One search; an error comes back as {"error": ...} so a single failure
    does not end the run."""
    try:
        resp = session.post(url, json=body, timeout=30)
    except Exception as exc:  # noqa: BLE001 - reported per spec, run goes on
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}
    if resp.status_code != 200:
        return {"error": f"HTTP {resp.status_code}: {resp.text[:160]}"}
    return resp.json()


def _hit_lines(result: dict) -> list[str]:
    if "error" in result:
        return [f"    !! {result['error']}"]
    hits = result.get("results") or []
    if not hits:
        return ["    (nothing under the relevance ceiling)"]
    return ["    {:<9}  {:<6}  {:<24}  {}".format(
        hit.get("match") or "embedding",
        "-" if hit.get("distance") is None else "%.3f" % hit["distance"],
        hit.get("framework") or "-", hit.get("title") or "")
        for hit in hits]


def _preview(values: list[str], count: int) -> str:
    more = f" (+{len(values) - count} more)" if len(values) > count else ""
    return (", ".join(values[:count]) or "-") + more


def _tier_counts(tiers: list[int]) -> str:
    """`t1 0, t2 9, t3 4, t4 27`: how the whole list divides."""
    return ", ".join(f"t{tier} {tiers.count(tier)}" for tier in (1, 2, 3, 4))


def render(entry: dict, *, dry_run: bool) -> str:
    lines = [
        f"== {entry['spec_id']}  [{entry['language']}]",
        f"   title:      {entry['title'] or '(none)'}",
        "   frameworks: " + (", ".join(
            name + (" (implied)" if name in entry["implied_frameworks"] else "")
            for name in entry["frameworks"]) or "(none: gated off, A only)"),
        f"   inputs:     {entry['files_shown']} file(s) shown, "
        f"{'design' if entry['has_design'] else 'no design'}, "
        f"diagnostics from {entry['feedback_from'] or 'nothing'}",
        f"   symbols:    {len(entry['symbols'])} ({_tier_counts(entry['tiers'])}): "
        + _preview([f"{name}[{tier}]" for name, tier
                    in zip(entry["symbols"], entry["tiers"])], 12),
        "   members:    " + _preview(
            [f"{name}[{origin}]" for name, origin
             in zip(entry["members"], entry["member_origins"])], 6),
    ]
    lines += [f"   query +{i}:   {q}" for i, q in enumerate(entry["queries"], 1)]
    for variant in VARIANTS:
        body = entry["requests"].get(variant)
        if body is None:
            continue
        if dry_run:
            lines.append(f"   {variant} would send: {json.dumps(body)[:400]}")
            continue
        result = entry["results"][variant]
        timing = (f"  ({result['elapsed_ms']} ms, {result.get('exact_hits', 0)} "
                  f"by title, {result.get('queries', 1)} queries)"
                  if "elapsed_ms" in result else "")
        lines.append(f"   {variant}:{timing}")
        lines += _hit_lines(result)
    return "\n".join(lines)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--archive", type=Path, default=ARCHIVE_SPECS,
                    help="directory of archived spec workspaces (read-only)")
    ap.add_argument("--server", default=os.getenv("CODING_MODEL_SERVER_IP", "127.0.0.1"))
    ap.add_argument("--port", default=os.getenv("CODING_MODEL_SERVER_PORT", "5000"))
    ap.add_argument("--spec", action="append", default=[],
                    help="only this spec id (repeatable)")
    ap.add_argument("--out", type=Path, help="also write everything as JSON")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the inputs for each spec; contact no server")
    args = ap.parse_args(argv)

    if not args.archive.is_dir():
        print(f"no archive at {args.archive}", file=sys.stderr)
        return 2
    spec_dirs = sorted(d for d in args.archive.iterdir()
                       if d.is_dir() and (d / "spec.md").is_file()
                       and (not args.spec or d.name in args.spec))

    session = url = None
    if not args.dry_run:
        key = admin_key()
        if not key:
            print("no ADMIN_API_KEY in the environment or the repository .env",
                  file=sys.stderr)
            return 2
        import requests
        session = requests.Session()
        session.headers.update({"X-Admin-Key": key})
        url = f"http://{args.server}:{args.port}/v1/memory/search"

    entries = []
    for spec_dir in spec_dirs:
        entry = spec_inputs(spec_dir)
        if entry is None:
            continue
        if not args.dry_run:
            entry["results"] = {variant: search(session, url, body)
                                for variant, body in entry["requests"].items()}
        entries.append(entry)
        print(render(entry, dry_run=args.dry_run), flush=True)
        print()

    gated_on = [e for e in entries if e["frameworks"]]
    # Pass the gate with nothing imported: the openings worth a second look.
    opened = [e for e in gated_on
              if set(e["frameworks"]) == set(e["implied_frameworks"])]
    summary = {
        "specs_in_archive": len(spec_dirs),
        "specs_covered": len(entries),
        "with_frameworks": len(gated_on),
        "with_implied_framework": sum(1 for e in gated_on
                                      if e["implied_frameworks"]),
        "gate_opened_by_implication": len(opened),
        "with_diagnostics": sum(1 for e in entries if e["feedback_from"]),
        "with_symbols": sum(1 for e in gated_on if e["symbols"]),
        "with_new_to_code": sum(1 for e in gated_on if 2 in e["tiers"]),
        "with_members": sum(1 for e in gated_on if e["members"]),
        "with_extra_queries": sum(1 for e in gated_on if e["queries"]),
    }
    print("{specs_covered} of {specs_in_archive} archived specs are in a covered "
          "language; {with_frameworks} pass the framework gate "
          "({with_implied_framework} gain a framework by implication, "
          "{gate_opened_by_implication} pass on implication alone; "
          "{with_symbols} with symbols, {with_new_to_code} with a "
          "symbol the spec or design names and the code does not use, "
          "{with_members} with members, {with_extra_queries} with extra "
          "queries); {with_diagnostics} have a saved build output with a "
          "located error".format(**summary))
    for e in opened:
        print(f"   gate opened by implication: {e['spec_id']}  "
              f"[{', '.join(e['frameworks'])}]  {e['title']}")
    if args.out:
        args.out.write_text(json.dumps(
            {"dry_run": args.dry_run, "summary": summary,
             "gate_opened_by_implication": [e["spec_id"] for e in opened],
             "specs": entries},
            indent=2), encoding="utf-8")
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

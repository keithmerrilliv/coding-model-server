# scripts/

Operational tools for this repository. Every script here is live; one-off
investigations that have served their purpose are in `archive/`, kept for
history and not maintained.

Run Python scripts from the repo root with `venv/bin/python scripts/<name>`.

## Release and merge

| Script | What it does |
| --- | --- |
| `merge_gate.sh <branch>` | The local merge gate: merges a branch into `main` in a temporary worktree, runs ruff, mypy and pytest on the **merged** tree there, and on green fast-forwards `main` and pushes it to `origin` and, when the checkout has one, to the `pipeline` remote (the local mirror); the checkout the services import never holds an ungated merge. Refuses only local changes to files the merge would overwrite; untracked files do not block it. Excludes `network`-marked tests; CI runs them. |
| `spec_cost.py SPEC... \| --all \| --since D [--until D] [--json]` | What a spec cost: tokens and model calls by role, model minutes, wall-clock split into model calls, waiting at gates answered outside the daemon and the rest, and GPU and CPU kWh integrated from the monitor's CSVs, split into active and waiting. Every number prints its coverage; an unmeasured one reads `n/m`, never zero. Overlapping specs are named, since each counts the host's draw. Not measured: Mac runner time, hosted judges (DEV-971). |
| `release_tag.sh vX.Y.Z [--execute]` | Dates the CHANGELOG heading, sets `version` in `pyproject.toml`, adds the README release row, tags, pushes and creates the GitHub release. Dry run by default, showing the bump and the row. Needs green CI on `HEAD`, a `## vX.Y.Z — unreleased` heading, and in that section a `<!-- readme: <theme> -->` line, which becomes the README row's theme and is left out of the release notes (DEV-977). |
| `reconcile_tickets.py [--repo R]... [--strict] [--json]` | Reads Jira and git and reports the gap: tickets shipped on `origin/main` but not Done, tickets Done with no commit anywhere, tickets Done whose commit exists only on this host, and every branch, stash or dirty path this host has not pushed. Run it on each host; the last bucket is what the other hosts cannot see (DEV-804). |
| `check_mermaid.mjs [repo]` | Parses every mermaid diagram in `README.md` and `docs/*.md`; exits 1 on a parse error. Uses the dashboard's mermaid (`cd dashboard && npm ci`). Run it after editing a diagram. |

## Deploy and hosts

| Script | What it does |
| --- | --- |
| `redeploy.sh [--restart-only] [--dry-run]` | Syncs the systemd units and restarts the Linux services. `--restart-only` needs no sudo. `--dry-run` prints the account, the folder and the unit changes and touches nothing. The installed units decide which account and folder the services keep; `--service-user` and `--deploy-root` move them. When they run from a separate copy marked as a deploy target, both modes first check out this checkout's `HEAD` there ([docs/SECURITY_MIGRATION.md](../docs/SECURITY_MIGRATION.md), section 8). Deploys nothing to the Mac: see [docs/MAC_RUNNER.md](../docs/MAC_RUNNER.md). |
| `mac_update_runner.sh [--execute]` | Run **on the Mac**, from the runner's checkout: pulls, reclaims leaked tart VMs, restarts the runner. Dry run by default. The other half of every deploy that touches `mac_runner/`. |
| `reclaim_tart_vms.sh` | Run on the Mac: deletes leaked `coding-model-runner` tart VMs. Called by `mac_update_runner.sh` and the runner itself. |
| `install_llama_server.sh <build/bin> [--execute]` | Installs a llama.cpp build into `tools/` (which production loads) with a rollback copy: repoints every versioned-library symlink, then checks with `ldd` and a sha that the new libraries are the ones that load, and rolls back by itself if not. Refuses while a model is loaded or a spec is mid-generation. `--rollback` restores the newest backup. Dry run by default. |
| `env_keys.sh [file]` | Lists the keys an `.env` sets, with value lengths only, never values. `CODING_MODEL_ENV_FILE` names the config file when the services have an account of their own. |
| `enable_rapl_reading.sh` | Lets the resource monitor read CPU package power (needs sudo once). |
| `monitor_resources.py` | GPU, CPU and power sampler behind `coding-model-monitor.service`. GPU power comes from NVML, so the unit must run the project venv (where `nvidia-ml-py` is installed), not the system interpreter. |
| `serve_dashboard.py` | Static server for the built dashboard (`dashboard/dist`); behind `coding-model-dashboard.service`. |

## Pipeline analysis

| Script | What it does |
| --- | --- |
| `failure_taxonomy.py` | Failures by class, agent and retry index, from the event store. |
| `agent_cost_stats.py` | Wall-clock and token cost per attempt, by agent and role. |
| `pipeline_branches.py <path-to-repo>` | Inventories a target repo's open `pipeline/*` delivery branches and lists the tests each would delete if merged as-is. Read-only. |
| `replay_testability_check.py [ref]` | Replays the design testability and completeness checks over every archived design, on `ref` vs the working tree, and prints what appears and disappears. **Run it before shipping any change to `design_testability.py`.** |
| `sweep_swift_prechecks.py` | The same idea for the Swift prechecks. |
| `auto_approve_gates.py <spec>` | Approves every gate of one spec in a loop. **Bypasses the human gates**; refuses unless `CODING_MODEL_ALLOW_AUTO_APPROVE=1`. Test drives only. Beside each approval it prints whether the gate policy would have covered that gate, and why not when it would not. |
| `add_script_key.sh <.env>` | Writes `SCRIPT_API_KEY` beside the admin key, without printing it. `auto_approve_gates.py` signs in with it. |

## Models, serving and evals

| Script | What it does |
| --- | --- |
| `download_models.py` | Downloads model GGUFs from Hugging Face. |
| `benchmark_prefill.py`, `benchmark_decode.py` | Prefill and decode speed through the real server path. |
| `benchmark_builds.py` | A/B two `llama-server` builds on the same model and flags. |
| `benchmark_roster_builds.py --new DIR [--agents …]` | Measures every roster model on `tools/` and on the build in `DIR`, each with the exact argv production passes it. Records VRAM, free VRAM, prefill and decode speed on a short prompt and a ~26K-token one, and temperature-0 output parity. Refuses to spawn while the card is in use. Run it before any llama.cpp upgrade. |
| `benchmark_moe_cache.py [--agents …] [--sizes …]` | Sweeps `--moe-cache-mib` (the GPU cache for experts `cpu_moe` keeps in host RAM) on the production argv of each CPU-expert rung, and stops growing the cache once free VRAM falls below `--floor-mib`. Same measurements as `benchmark_roster_builds.py`. On build 573 (2026-12-04) every size slowed decode (DEV-979); rerun it after a llama.cpp upgrade. |
| `_llama_bench.py` | Shared harness for the benchmarks above. |
| `sweep_cpu_moe.py` | Sweeps `--n-cpu-moe` per agent to find each model's expert-offload point. |
| `eval_agents.py` + `eval_tasks.json` | Blind, counterbalanced head-to-head between two agents, scored by an external judge. |
| `replay_synthesis.py <agent> [--specs …] [--population done] [--prompt-only]` | Replays every archived synthesis through `<agent>`, using the daemon's own synthesis code on scratch copies of the workspace and the database as they stood when synthesis started. It scores the output with the pipeline's tests, pinned to the commit the run was planned against, and writes one JSONL row per spec to `var/replay_synthesis/`. Read-only against the archive. Model calls hit the live server, so run it with nothing in flight. `--prompt-only` hashes the prompts without calling a model. |
| `replay_reviewer.py select` / `run -a <agent> … --out FILE` / `report FILE …` | The reviewer's counterpart to the golden set (DEV-1070). `select` cuts `eval/reviewer_set_v2.json` from archived code-review gates: attempts that were approved on a green suite and delivered (`good`), rejected on a green suite (`bad_green`), or rejected with failing tests (`bad_tests`). `run` sends each reviewer the prompt the pipeline would build for that attempt and scores the parsed verdict (FAIL on a bad case, PASS on a good one); it waits while a spec is in flight and resumes from its output file. `eval/reviewer_set_kinds.json` labels each bad case by hand with where its defect lies (`source`, `tests`, `spec`, `unseen`); only `source` is something the reviewer can be held to. `report` prints right answers per class and on the `source` cases, and, for each pair of reviewers, the `source` cases only one of them caught. Only the verdict is scored: reviews are kept under `<out>.reviews/` for reading. |

## Apple Deep Docs maintenance

| Script | What it does |
| --- | --- |
| `update_deep_docs_mcp.sh` | Updates the vendored Apple Deep Docs MCP and keeps the update only if it still works; behind `coding-model-mcp-update.timer`. |

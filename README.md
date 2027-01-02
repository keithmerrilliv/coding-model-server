# Coding Model Multi-Agent Server

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A local, self-hosted multi-agent coding system. You give it a markdown spec; a
pipeline of specialised agents plans, designs, implements, compiles, tests and
repairs the result, stopping at review gates for a human decision. Everything
runs on your own hardware — an OpenAI-compatible llama.cpp server with automatic
VRAM management underneath, and an agentic CLI client on top that executes
shell commands, edits files and searches codebases locally.

It is built around the assumption that **the agents will be wrong**, and that
the interesting engineering is in what catches them: compiling before a human is
asked to review, breaking the code on purpose to see whether its tests can fail
at all, routing a recurring diagnostic back to whoever actually caused it,
rolling back a "repair" that made the build worse, and refusing to tell a model
its code failed to compile when it did not.

It writes Python, JavaScript and TypeScript, and C++, tested on the server in a
real checkout of the repository, and Swift and Objective-C, tested on one or
more Macs.

**Two things are not in this repository and you must supply them before
anything runs:** a llama.cpp `llama-server` build (`tools/`, see
[TUTORIAL §5.3](docs/TUTORIAL.md#53-updating-the-llama-server-binary)) and GGUF
model weights. "Coding Model" is this project's name for the server and client
together.

[Results so far](#results-so-far), including the failures, are below.

## Releases

| Release | Date | Theme |
|---|---|---|
| **v0.8.0** | 2026-12-28 | **Accountable autonomy.** Every gate answer records who or what gave it and every spec reports what it cost; roster changes are decided on a frozen golden set replayed three times per agent; and a written policy can answer low-consequence gates inside a spend ceiling, with a sampled audit. Qwen4-35B-A3B takes the implementer slot, and Jira becomes a one-way mirror. |
| **v0.7.1** | 2026-12-06 | **Model refresh.** `llama-server` moves to upstream v1.1.1 with a GPU expert cache on the reviewer and deep-implementer rungs, `moe_implementer` runs Ornith-1.5-122B in place of MiniMax M2.5, and `ornith` gets its publisher's sampling and an edit parser that reads its envelopes; a spec can no longer wedge in EXECUTING, and the waits that had none have a bound. |
| **v0.7.0** | 2026-10-30 | **Roster and serving.** The reviewer moves to Qwen3.8-Flash-Next, the design phase to Qwen3.8-27B and `llama-server` to upstream v0.7.0, each on a blind eval; `ornith` joins the implementer rotation, and the plan gate refuses acceptance criteria no run can decide. |
| **v0.6.1** | 2026-10-03 | **Serving and stability.** `llama-server` moves to upstream v0.5.0, the server survives a bad boot, and a VM that never ran the code can no longer reach a review gate. |
| **v0.6.0** | 2026-09-29 | **Layering.** Imports point one way, each decision has one home, and language-specific logic sits behind one interface. The roster is what telemetry says is used. |
| **v0.5.0** | 2026-09-27 | **Honest guards.** A guard reports what it observed and names a cause only when it has isolated one. Runs 56–68 all reached release approval, and LLab (Objective-C and C++) joined Electric Sheep and Centipede as a third target. |
| **v0.4.0** | 2026-09-22 | **The Swift loop.** The implementer loop learns the compiler's shape: host-side Swift prechecks, a diagnostic-to-fix table in retry prompts, retrieval measured on the role that writes the code. |
| **v0.3.0** | 2026-09-20 | **Serving.** `llama-server` moves to upstream v0.4.1, and the architect stops paying for prompt depth. |
| **v0.2.0** | 2026-09-16 | **A kernel under the pipeline.** The decisions that kept killing runs moved out of the daemon into four typed modules, behind a fault-injecting test tier. |
| **v0.1.0** | 2026-08-19 | **Proof of concept.** Two specs went from markdown to an approved, test-passing patch against a real macOS app with no human writing code. |

v0.1.0 proved the shape was right, not that the thing was reliable, and
everything since has been finding out why two specs was not enough. The core of
that is the kernel v0.2.0 introduced. To be accurate about it: the daemon did
not shrink, it is larger than it was. What moved was the *deciding*, not the
line count, and the daemon is still the dispatch loop and the biggest file here:

| | What it owns | Why it exists |
|---|---|---|
| `workspace.py` | One door for every artifact write | A reviewer overwrote the implementer's file at the same path and delivery shipped the overwrite — a 6-line stub in place of a 419-line suite, past a green gate ([DEV-602](https://keith-merrill4.atlassian.net/browse/DEV-602)) |
| `outcome.py` | One classifier, one disposition | Sixteen catch sites each decided for themselves whether a failure was the model's fault. A dead server was charged to the implementer ([DEV-629](https://keith-merrill4.atlassian.net/browse/DEV-629)) |
| `context.py` | One repository read, one prompt budget | Seven per-role fetches with seven outage behaviours; per-section limits that nothing summed, until a prompt passed 1 MB into an HTTP 413 ([DEV-632](https://keith-merrill4.atlassian.net/browse/DEV-632), [DEV-633](https://keith-merrill4.atlassian.net/browse/DEV-633)) |
| `retry_policy.py` | A retry must differ from the attempt before it | Five attempts, four agents, six distinct signatures for what were two defects ([DEV-631](https://keith-merrill4.atlassian.net/browse/DEV-631)) |

Underneath them, a **seam tier** ([DEV-634](https://keith-merrill4.atlassian.net/browse/DEV-634)):
83 tests that inject one fault each — a dead runner, a truncated completion, a
413, a sandbox that will not provision — through the *real* dispatch loop. Those
faults used to be found by live runs, hours at a time.

**The pipeline now works on itself.** From run 17 the target became this
repository: specs that modify the daemon, run in its own sandbox, land on a
`pipeline/` branch. Run 17 was the first time it changed its own daemon and
delivered with nobody editing the code. Run 39 was the first Swift suite it
wrote and ran to green end to end. Most of the tickets above were found that
way, by the thing being fixed.

**What has not changed:**

- **No per-agent success rates.** Rotation is failure-triggered, so an agent's
  position in it confounds its rate ([DEV-530](https://keith-merrill4.atlassian.net/browse/DEV-530)).
  Every dispatch now records what preceded it; the comparison itself is not run.
- **Delivery lands a branch, not a merge.** A human reviews and merges, always.
- **A Mac runner can lag.** There may be several since v0.9.0, and a run goes to
  the first free one that fits. A run once built a
  whole feature slice on a clone two slices behind origin, and every stage
  reported success ([DEV-701](https://keith-merrill4.atlassian.net/browse/DEV-701)).
  A read now reports which commit served it, `/v1/version` reports the code the
  runner is serving ([DEV-805](https://keith-merrill4.atlassian.net/browse/DEV-805)),
  and delivery refuses a branch whose stale base would delete tests
  ([DEV-756](https://keith-merrill4.atlassian.net/browse/DEV-756)). Dispatch
  itself still only warns on a stale clone; see [docs/MAC_RUNNER.md](docs/MAC_RUNNER.md).
- **It still needs a human at the gates.** That is the design, not a gap.

Full ticket-by-ticket detail: [CHANGELOG.md](CHANGELOG.md).


**Contents:** [Releases](#releases) · [Architecture](#architecture) · [Quick Start](#quick-start) ·
[Agents](#agents) · [Client Commands](#client-commands) ·
[Tool System](#tool-system) · [Context Management](#context-management) ·
[Autonomous Mode](#autonomous-mode) · [API](#api) ·
[Project Structure](#project-structure) · [License](#license)

## Architecture

```
┌───────────────────────────────────┐                        ┌─────────────────────────────────────┐
│ Client (macOS/Linux)              │                        │ Server (Linux + GPU)                │
├───────────────────────────────────┤                        ├─────────────────────────────────────┤
│ src/coding_model_client/          │                        │ coding_model_server.server          │
│   main.py                         │                        │   (FastAPI :5000)                   │
│   orchestrator.py                 │                        │                                     │
│   completion.py                   │        HTTP/SSE        │ ├─ routes/ (chat, tools,            │
│   compaction.py                   │◄──────────────────────►│ │    autonomous, admin, meta)       │
│   commands.py                     │  /v1/chat/completions  │ ├─ llama_server backend             │
│   history.py                      │                        │ │    (one llama-server subprocess)  │
│                                   │                        │ ├─ web_search_service               │
│ imports                           │                        │ ├─ mcp_service (Apple Deep Docs)    │
│ coding_model_server.tool_handlers │                        │ └─ orchestrator_daemon (autonomous) │
│ and runs tools LOCALLY            │                        │                                     │
└───────────────────────────────────┘                        └─────────────────────────────────────┘
```

**Tools run on the client.** `tool_handlers/` ships inside the `coding_model_server`
package, but the server never executes a tool — it only emits markers in the
model's response. The client imports that package and runs shell commands and
file edits on the operator's own machine, under the operator's permission mode.

**Single backend**: Every agent runs on a `llama-server` subprocess, almost
all with expert offload (`--cpu-moe` / `--n-cpu-moe`) — attention sublayers on
GPU, MoE expert weights on CPU, so `ngl` can push nearly all attention layers
onto a 16 GB card. On a 32 GB card most models fit whole. The old in-process `llama_cpp` backend was retired in April
2026; there is no backend switch left to make. `routes/chat.py` routes solely
through `LlamaServerManager` (`llama_server.py`).

**VRAM coordination**: Only one model is loaded at a time. A model swap waits
for any in-flight request to drain (and for the GPU to actually release VRAM)
before launching the next subprocess, so concurrent agent switches don't OOM.

**On-demand loading**: Models load when first requested and unload when
idle (30-min watchdog; in-flight requests block the kill).

## Quick Start

### Prerequisites

Read this first — two of these are **not** installed for you, and the server
will not start without them.

| | |
|---|---|
| **OS / hardware** | Linux with one GPU for the server: NVIDIA through CUDA, or AMD through Vulkan. The reference server has run on a Radeon AI PRO R9700 (32 GB) since 2026-12-30 and on an RTX 5080 (16 GB) before. The client runs on macOS or Linux. |
| **Python** | 3.10 or newer; 3.12 is what CI and mypy run against |
| **CUDA** (NVIDIA only) | **13.2**, what the reference build ran. 13.4 matched it on prefill and VRAM but changed the inference numerics and cost ~9% on decode ([DEV-745](https://keith-merrill4.atlassian.net/browse/DEV-745)); measurements do not transfer across a toolkit change. |
| **`tools/llama-server`** | **You must supply this.** A llama.cpp build plus its shared libraries. It is the only inference backend, it is not in this repo, and `setup.sh` does not fetch it. `docs/TUTORIAL.md` §5.3 says where to download one or how to build it. |
| **Model weights** | **You must supply these.** No GGUF ships here. `.env.example` lists the model slots; every one is optional, so start with a single small model and add more later. |
| **VRAM** | Whatever you have. Most agents run with expert offload (`--cpu-moe`), keeping attention on the GPU and MoE experts on CPU, so a 16 GB card runs models far larger than it could hold. `MODEL_CARD=r9700` picks the settings measured on that card. |
| **C++ specs** | `cmake`, `make` and a C++ compiler, only for projects tested with `framework: ctest`. |

```bash
git clone https://github.com/keithmerrilliv/coding-model-server.git
cd coding-model-server
./bin/setup.sh              # venv + `pip install -e .` + seeds .env
```

Then edit your `.env` before first launch. **`ADMIN_API_KEY` is required** — every
launch path refuses to start with it empty or left at a placeholder:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # generate one
```

For a purely local experiment, `CODING_MODEL_ALLOW_UNAUTH=1` permits an empty
key, but only when `HOST` is loopback.

```bash
./bin/start.sh              # starts on port 5000
curl localhost:5000/health  # sanity check
```

Dependencies live in `pyproject.toml` (single source of truth). `bin/setup.sh`
runs `pip install -e .`, which installs the core deps, makes the three `src/`
packages importable, and wires the `coding-model-client` / `coding-model-autonomous` console
scripts. For the client's optional niceties (rich output) add the
extra: `pip install -e '.[client]'`.

Or as a systemd service. The units in `systemd/` are **templates** — they ship
with `/home/youruser` placeholders, so substitute before installing:

```bash
sed -e "s|/home/youruser|$HOME|g" -e "s|^User=youruser|User=$USER|" \
    -e "s|^Group=youruser|Group=$USER|" systemd/coding-model-server.service \
  | sudo tee /etc/systemd/system/coding-model-server.service
sudo systemctl daemon-reload
sudo systemctl enable --now coding-model-server
journalctl -u coding-model-server -f   # view logs
```

`systemd/` ships four services you will want — `coding-model-server` (inference
API), `coding-model-orchestrator` (autonomous mode), `coding-model-dashboard`
(static dashboard on :3001) and `coding-model-monitor` (resource sampler) — plus
one optional timer-driven job, `coding-model-mcp-update`, which only matters if
you use the Apple Deep Docs MCP. Every one is a template; substitute as above.

After pulling code or editing a `systemd/*.service` unit, redeploy the running
services (syncs units, reloads, restarts server → orchestrator → dashboard in
order, waits for `/health`):
```bash
sudo bash scripts/redeploy.sh
```
No reinstall needed — the venv is an editable install, so a restart picks up
code changes. The script backs up the installed units before overwriting.
`bash scripts/redeploy.sh --dry-run` shows what it would change first. The
services keep the account and folder their installed units name, whoever runs
the script and from whichever checkout; to run them under an account of their
own, see [docs/SECURITY_MIGRATION.md](docs/SECURITY_MIGRATION.md), section 8.

**This redeploys the Linux server only.** `mac_runner/` deploys on the Mac, by a
pull there (`scripts/mac_update_runner.sh --execute`), and a server redeploy
leaves it untouched. [docs/MAC_RUNNER.md](docs/MAC_RUNNER.md) has the two-host
rule and how to check which commit the runner is serving. Every live script is
listed in [scripts/README.md](scripts/README.md).

### Client (macOS or Linux)

```bash
./bin/start-client.sh                          # Default agent (implementer)
./bin/start-client.sh --model dense_architect  # Specific agent
./bin/start-client.sh --name my-project        # Named session
```

`pip install -e .` also puts `coding-model-client` on your PATH; it takes the
same flags.

## Agents

Each agent maps to a model configuration and system prompt, both defined in
`src/coding_model_server/roster.py` (read as `Config.AGENTS`). Switch with
`/agent <name>` or `@agent_name message`.

**On the R9700, which the reference server runs on**, with Vulkan and the
publishers' draft models where there are some: `implementer` writes 103 tokens a
second on real pipeline prompts, `glimmer_implementer` and `glimmer_reviewer` 85
([DEV-1214](https://keith-merrill4.atlassian.net/browse/DEV-1214), 2026-12-31),
`qwen38_architect` 65, and `deep_reviewer`, which does not fit the card, 16.

**The table is for the RTX 5080:** decode tok/s measured end-to-end, 2026-07-14
where a row names no other date (see
[TUTORIAL.md](docs/TUTORIAL.md#stage-5-prefill-gpu--cpu)
for method, prefill figures, and the caveat about raw-vs-proxy numbers).

| Agent | Role | Model | Active/Total | Context | KV | GPU offload | Decode tok/s |
|-------|------|-------|--------------|---------|-----|-------------|-----:|
| `implementer` | Default implementation (Qwen4 since DEV-1033) | Qwen4-35B-A3B UD-Q4_K_M | 3B/35B + 11.5 GB n-gram table | 64K | Q8_0 | ngl 41, n_cpu_moe 26, `--reasoning-budget 8192` (DEV-1040); publisher sampling: temperature 1.0, top_p 0.95, top_k 20 | 43 short, 40 at a 20K-token prompt (v1.1.1, 2026-12-08) |
| `deep_reviewer` | Evaluation only since DEV-1208 (the reviewer before) | Qwen3.8-Flash-Next UD-Q4_K_XL | 6B/125B + 51B n-gram | 128K | Q8_0 | ngl 49, cpu_moe, expert cache 3456 MiB at 0.95 CPU share (DEV-979), `reasoning_effort=medium` | 25.0 ¶ |
| `synthesizer` | Synthesis and its repair round | Qwen3.8-Flash-Next UD-Q4_K_XL (shares `deep_reviewer`'s process) | 6B/125B + 51B n-gram | 128K | Q8_0 | ngl 49, cpu_moe, expert cache 3456 MiB at 0.95 CPU share (DEV-979), `reasoning_effort=medium` | 25.0 ¶ |
| `dense_architect` | Planner | Qwen3.6-27B MTP Q4_K_M (dense) | 27B dense | 64K | Q4_0 | ngl 66, **n_cpu_ffn 33**, MTP speculative decode | 17.4 † |
| `qwen38_architect` | Architect, the design phase (DEV-928) | Qwen3.8-27B UD-Q4_K_M (dense) | 27B dense | 64K | Q4_0 | ngl 66, n_cpu_ffn 38, MTP speculative decode, `reasoning_effort=medium` | 20.5 ‡ |
| `qwen38_architect_160k` / `_192k` | Architect window fallback (DEV-1008): only when a design prompt does not fit 64K | Qwen3.8-27B UD-Q4_K_M (same weights) | 27B dense | 160K / 192K | Q4_0 | n_cpu_ffn 60 / 65 | 12.3 / 11.2 at ~97K depth |
| `implementer_128k` / `_192k`, `ornith_128k` / `_192k` | Window tiers: where a prompt goes when it does not fit the 64K agent (DEV-1036, DEV-1043) | Same weights as `implementer` (Qwen4) and `ornith` | 3B/35B | 128K / 192K | Q8_0 | n_cpu_moe 30 / 34 (Qwen4), 24 / 27 (Ornith) | Qwen4 29.9 / 24.2, Ornith 40.1 / 32.1 with the window nearly full |
| `glimmer_implementer` | Retry-only implementation, first in line after `implementer` (DEV-1211) | Muse Glimmer 1.5 30B UD-Q4_K_XL (dense) | 30B dense | 128K | Q8_0 | ngl 99, n_cpu_ffn 16, `--reasoning-budget 8192`, `reasoning_effort=high`; publisher sampling: temperature 1.0, top_p 0.95, top_k 64 | 14.9 short, 13.9 at a 26K-token prompt (v1.1.1, 2026-12-30) |
| `glimmer_reviewer` | Reviewer (DEV-1208) | Muse Glimmer 1.5 30B UD-Q4_K_XL (shares `glimmer_implementer`'s process) | 30B dense | 128K | Q8_0 | as above | as above |
| `ornith` | Retry-only implementation (DEV-931) | Ornith-1.5-35B-A3B Q4_K_M | 3B/35B | 64K | Q8_0 | ngl 41, n_cpu_moe 20, `--reasoning-budget 4096` (DEV-931); publisher sampling: temperature 0.6, top_p 0.95, top_k 20 (DEV-989) | 72.7 ‡ |

† Measured 2026-09-19 through the managed path on a 53,333-token architect
prompt ([DEV-744](https://keith-merrill4.atlassian.net/browse/DEV-744)); the old
rung read 8.3–9.0 t/s at the same depth. The other rows in this table do not
state their prompt depth and predate that measurement, so they are not directly
comparable to it — re-measuring the roster on one basis is
[DEV-95](https://keith-merrill4.atlassian.net/browse/DEV-95).

¶ Short-prompt decode on llama-server v1.1.1 with the expert cache, 512 tokens
from a cold cache ([DEV-979](https://keith-merrill4.atlassian.net/browse/DEV-979),
2026-12-04). The same bench without the cache read 19.9
(`deep_reviewer`). Upstream's `moe-cache-tune.py` measured about 25 warm over a
few thousand tokens.

‡ Short-prompt decode on llama-server v0.7.0 (DEV-933 benchmark, 2026-10-21);
the 122B it replaced read 20.6 on the same bench. Through the chat path the
two matched on wall at depth (DEV-934).

**The roster is what the telemetry says is used.** `scripts/agent_usage.py`
reads every request the server logged, the pipeline's own events, and what the
daemon would dispatch to; an agent nothing wires and nothing has requested for
a week is retired. DEV-839 retired eight that way (`reviewer`, `debugger`,
`moe_architect`, `brainstorm`, `native_implementer`, and the eval arms
`dense_architect_nothink`, `qwen38_architect` and `glimmer_architect`), along
with their model files. `qwen38_architect` came back as an eval arm at
`reasoning_effort=medium` and won the design phase (DEV-928). A new model joins as an agent entry, gets evaluated,
and leaves the same way if it does not earn a slot.

`implementer` runs Qwen4-35B-A3B since 2026-12-08 (DEV-1033). On golden set v1
(DEV-978) it passed 46% of 81 replays against 41% for Qwen3.6-35B-A3B on the
same 27 cases, at a median 1.1 model minutes a replay against 2.7, which meets
the instrument's rule for taking a slot: no worse, at 25% less model time or
better. The previous model stays loadable as the eval-only `qwen36`, which is
in no rotation, tier or allowed list. Flint 1.1 was measured in the same run
(31% at 5.2 minutes) and again at a 128K window, and was retired on 2026-12-10.

`moe_implementer` (Ornith-1.5-122B) was retired on 2026-12-10 (DEV-1056),
largely because it was too slow: on golden set v1 it passed 53% of the common
cases against the implementer's 56%, at a median 4.5 model minutes a replay,
and passed no case the implementer fails. Tier `extreme` now starts on
`implementer`. The rotation is `implementer`, `glimmer_implementer`, `ornith`,
ordered by how likely each is to pass where `implementer` failed (DEV-1211). A prompt too large for a 64K window goes to the same models
at 128K or 192K; `deep_implementer` (Qwen3-Coder-Next, 80B at 256K), which took
those prompts before, was retired on 2026-12-28 (DEV-1043). `ornith` joined the rotation
(DEV-931) **retry-only**: it is deliberately absent from
`ALLOWED_IMPLEMENTER_AGENTS` and the complexity-tier map, so neither an
architect recommendation nor a tier default can put it on attempt 1. Attempt 1
is the only attempt whose agent is chosen rather than rotated into, which makes
it the only one comparable across runs (DEV-431), and keeping a new model off it
leaves that comparison intact. Registration is also what arms the prompt-fit
check: the allocator reads each agent's window off its config.

**Expert offload.** `cpu_moe=True` (`--cpu-moe`) keeps *all* MoE expert weights
on CPU. `n_cpu_moe=N` (`--n-cpu-moe N`) keeps only the first N layers' experts
on CPU and pushes the rest onto the GPU — faster decode, bounded by VRAM. The
agents tuned with `n_cpu_moe` trade context for decode speed; see the
per-config comments in `roster.py`, which record the measurements. KV-cache preference is Q8_0 wherever it fits —
KV-quant noise produces diffuse quality degradation that is harder to manage
than a smaller context.

**No aliases.** `Config.AGENT_ALIASES` can map an extra name to an agent for
`request.model`, the `.env` `AUTONOMOUS_*_AGENT` settings and the client's
`--model` / `@name`, and `scripts/agent_usage.py` reports whether each is still
requested. It is empty: an alias nobody requests is retired (the six
model-versioned ones with DEV-839, `architect` with DEV-945), and `architect`
in particular would be ambiguous, since `dense_architect` plans and
`qwen38_architect` designs. Use the canonical name.

## Client Commands

### General
| Command | Description |
|---------|-------------|
| `/help` | Show all commands and available agents |
| `/exit`, `/quit` | Exit the CLI |
| `/agent <name>` | Switch agent |
| `/clear` | Clear conversation history |
| `/resume` | Resume interrupted multi-agent tasks |
| `/history`, `/history clear` | Show or clear command history |
| `@agent msg` | Switch agent and send message in one go (multiple `@`s allowed) |

### Session & Display
| Command | Description |
|---------|-------------|
| `/sessions` | List all saved sessions with metadata |
| `/session <name>` | Switch to an existing session |
| `/session new <name>` | Create and switch to a new session |
| `/rename <name>` | Rename current session (migrates file) |
| `/context` | Show context window usage |
| `/compact` | Model-generated conversation summary |
| `/verbose` | Toggle verbose vs compact tool-output display |

### Security
| Command | Description |
|---------|-------------|
| `/permissions` | Cycle permission mode (default/acceptEdits/yolo) |
| `/workspace [dir]` | Show or set where the agent may write. Defaults to a temp dir; writes outside it are refused in every mode. |
| `/undo` | Revert the last file modification |

### Tools
| Command | Description |
|---------|-------------|
| `/review` | Fan the uncommitted git diff out to 4 judges (Claude, Gemini, `implementer`, `deep_reviewer`) |
| `/apple <tool> <args>` | Apple Deep Docs MCP (server-side) |

## Tool System

Agents execute tools by emitting markers in their responses. The full reference
the model sees is `Config.BASE_TOOLS`, defined in `src/coding_model_server/agent_prompts.py`.

| Marker | Purpose |
|--------|---------|
| `<<<REMOTE_EXEC>>>command` | Execute shell command |
| `<<<READ_FILE>>>path` | Read file contents |
| `<<<WRITE_FILE>>>path\ncontent` | Write file |
| `<<<EDIT_FILE>>>path\n<<<OLD>>>\ntext\n<<<NEW>>>\ntext` | Edit file (search/replace) |
| `<<<LIST_DIR>>>path` | List directory |
| `<<<GLOB>>>pattern` | Find files by pattern |
| `<<<GREP>>>pattern\|path\|options` | Search file contents |
| `<<<WEB_SEARCH>>>query` | Web search |
| `<<<APPLE_DEEP_DOCS>>>{"tool":...}` | Apple docs (server MCP) |
| `<<<SCRATCHPAD>>>` | Update working memory (FACTS, OPEN_QUESTIONS, DEAD_ENDS) |
| `<<<PLAN>>>` | Create/update a retrieval plan |
| `<<<CONFIDENCE>>>N` | Report confidence 0–100 |

Interactive agents also get a **continuation protocol**: told the response won't
fit the output budget, the model ends with `<<<CONTINUE>>>` and a `REMAINING:`
list, and the client automatically requests the rest, feeding the model's own
REMAINING list back to it (up to 5 continuations). The same happens on a hard
cut-off (`finish_reason == "length"`). Programmatic callers get a
budget-guidance variant with no continuation protocol, because a single-shot
request has no continuation turn.

### Permission Modes

- **default**: Prompts for approval on every operation
- **acceptEdits**: Auto-approves file operations, prompts for shell commands
- **yolo**: Auto-approves file operations. Shell commands *still* prompt unless
  `ALLOW_REMOTE_EXEC_YOLO=1` is also set — and even then, only allow-listed
  commands run silently.

### Safety Features

- **Allow-list for unattended shell** (not a denylist): a command runs without a
  prompt only if its base binary is in `READONLY_COMMANDS`, `BUILD_TEST_COMMANDS`,
  or is a read-only `git` subcommand — and contains no shell metacharacters
  (`| & ; $ \` > < ( )`), which could chain past the check. Anything unrecognised
  prompts. Extend with `EXTRA_AUTO_APPROVE_COMMANDS`.
- **Protected paths**: always require confirmation, in every permission mode.
  Covers version control and key material (`.git/`, `.ssh/`, `.gnupg/`), system
  dirs (`/etc/`, `/usr/`, `/bin/`, `/sbin/`, `/root/`, `/var/db/`), macOS secret
  stores (Keychains, Safari/Chrome/Firefox cookie and password stores), cloud and
  registry credentials (`~/.aws/`, `~/.config/gcloud/`, `~/.kube/`, `~/.docker/`,
  `~/.netrc`, `~/.git-credentials`, `~/.npmrc`, `~/.pypirc`), and files like
  `.env`, `id_rsa`, `authorized_keys`.

  Both the candidate path *and* the protected roots are resolved through
  `realpath`, so a symlink can't smuggle a path past the check — and a
  platform symlink (macOS maps `/etc` to `/private/etc`) can't accidentally
  disable one either. Matching is boundary-aware, so `/usrfoo` does not match
  `/usr`.

  This list matters more than it looks: reads are **not** confined to the
  workspace (the agent needs to read source elsewhere for context), and the agent
  also has outbound-fetch tools — so an unprompted read of a secret store is the
  first half of an exfiltration primitive.
- **Dangerous command warnings**: `rm -r`, `sudo`, `chmod 777`, `git push --force`
  warn even in yolo mode.
- **Deny rules**: `rm -rf /`, `rm -rf ~`, `find / -delete`, `shutil.rmtree('/')`,
  raw block-device writes, fork bombs — unconditionally blocked. These are a
  *backstop*, not the security boundary; the allow-list above is.
- **Write-loop detection**: Blocks after 3 writes to the same file per task
- **Response-level loop detection**: Breaks after 3 identical responses
- **Checkpoint/undo**: File modifications backed up for `/undo`

## Context Management

Two automatic tiers, on top of a per-request compression pass:

- **Compression** (every request): older tool outputs (>500 chars) and large
  assistant messages (>2000 chars) are truncated to head+tail summaries in the
  outgoing view. The stored history is untouched.
- **Tier 1 — model-generated compaction** (120K chars): the LLM summarizes the
  conversation into a structured 9-section format.
- **Tier 2 — hard trim** (150K chars, `HISTORY_CHAR_BUDGET`): drops the oldest
  25% of messages as a last resort.

Manual compaction available via `/compact`.

## Autonomous Mode

A separate service mode where you submit a markdown spec and the system autonomously develops, tests, and presents software for your review.

```bash
coding-model-autonomous submit spec.md          # Submit a spec
coding-model-autonomous status <spec_id>        # Watch progress (omit id to list)
coding-model-autonomous gates                   # Review and approve gates
coding-model-autonomous review <gate_id> --approve [--notes ...] [--as human|session] [--by NAME]
coding-model-autonomous events <spec_id>        # Event log (alias: logs)
coding-model-autonomous cancel <spec_id> --reason "…"   # Stop a run; open gates cancelled, reason recorded
coding-model-autonomous redeliver <spec_id>     # Deliver a DONE spec's artifacts to its pipeline branch again
coding-model-autonomous swap-reset              # Clear a wedged model swap without a restart
```

**Pipeline:** Planner (`dense_architect`) → *plan approval gate* → Architect (`qwen38_architect`) →
*design review gate* → Implementer → *code review gate* → Reviewer + tests →
*release gate* → DONE. A planner that needs more information opens a
*clarification* gate instead of guessing.

**Human in the loop:** Every major transition requires your explicit approval — the system blocks at review gates until you approve or reject. Rejection notes feed back into the agent for a retry. If Jira is configured (`JIRA_*` env vars), gates sync to a Jira board with native email notifications so you can approve from anywhere.

**Jira is optional, and it is a shared, rate-limited dependency.** Leave `JIRA_URL`
unset and the pipeline uses an in-memory `FakeJiraClient`; nothing external is
touched and nothing is lost. When you do configure it, the orchestrator's own sync
and any interactive session you run both authenticate as the *same* Atlassian
account and share one concurrency budget. Two of them working at once — a daemon
mirroring gates while you or an agent read and comment from another machine — makes
calls time out on both sides. The timeouts cluster rather than arriving evenly,
which is what tells you it is contention and not an outage.

Two rules follow, and the second one bites:

- **A timed-out write may still have landed.** Verify with a cheap keyed read
  before re-sending anything. Retrying blind is how you get duplicate issues and
  duplicate comments.
- **Do not interleave Jira calls with a long local job.** Finish the local work,
  then do the Jira pass in one burst, batching queries by key where you can.

**Sandboxed tests:** LLM-generated tests run under bubblewrap (`--unshare-all`)
with a seccomp-BPF filter. Set `CODING_MODEL_ALLOW_UNSANDBOXED_TESTS=1` to opt
out (not recommended — tests then run with the orchestrator's privileges).

**Orchestrator daemon:** Runs as a separate systemd unit (`coding-model-orchestrator.service`). Polls the SQLite task store, calls agents via the inference API, runs tests via subprocess. Independent of the interactive client.

**[docs/PIPELINE.md](docs/PIPELINE.md) is the map** — state machine, the
build-output classifier, where a failure routes and who pays for it, and the
budget table. Read it before changing anything in the orchestrator.
`docs/TUTORIAL.md` is the end-to-end walkthrough.

### Results so far

Honest version, because the failures are the useful part.

**Where it stands (v0.5.0).** Thirteen consecutive runs, 56 to 68, reached
release approval, across three target repos: Electric Sheep (a visionOS and
macOS Swift app), Centipede (a SwiftPM game) and LLab (Objective-C and C++,
tested through Swift's C++ interop). Nine were pushed by the pipeline and four
were delivered by hand. The run table below records every documented run, the
failures included, and says why each one went the way it did.

**Where it started (v0.1.0).** Two specs went from markdown spec to an
approved, test-passing patch against a real macOS Swift app — a Stop button
that cancels in-flight generation, and a top-k sampling mask — every line
written by the pipeline. The first was as clean as it sounds: design approved
first attempt, implementer's first attempt compiled, suite green. The second
earned it the hard way: one design rejection and four code-review rejections,
each rejection's notes feeding the retry — including one where the reviewer's
note contained the exact fix. No human edited the code; the review notes are
where the human steering lives. Each approved run now lands on a
`pipeline/<spec_id>` branch of the target repo, force-pushed and
pipeline-owned; the operator reviews and merges (DEV-535).

**The spec that taught the most.** A harder greenfield spec — the logic core of
a Centipede clone: seeded mushroom field, chain locomotion, split-on-hit, 17
acceptance criteria — failed **eleven times before run 12 completed it**, and
its sibling (the complete game, WebGPU) completed the next day:

| Run | How far it got |
|----|----|
| 1 | Five implementer attempts, none compiled |
| 3 | Reached synthesis; three design-level Swift errors consumed the retry budget |
| 5 | **First end-to-end run.** 21 tests executed, 12 passed — failures behavioural, not structural |
| 6 | Two words from compiling: a struct reached through `Dictionary` needed `Equatable` |
| 7–8 | Died on generated files missing `import Foundation`; a repair round then made the build *worse* |
| 9 | **Compiled.** All 19 tests launched, then the process trapped — one inverted conditional emptied a collection every tick |
| 10 | Reached the synthesis repair round, which invented a file redeclaring a protected type it was never shown; two independent defences both missed it |
| 11 | Six designs of fix-what-was-named, break-what-was-adjacent; one design declared the same type three times with its own deliberation left in the document |
| 12 | **Completed.** Eight designs — the eighth a verbatim transcription of a document the reviewer corrected by hand — then five implementer attempts to 20/20 tests green |
| 13 | **Completed** — the sibling spec, a full WebGPU Centipede, greenfield: three designs, five attempts, 16 criterion tests green, done in one evening |

Run 9's defect had been flagged by the Swift compiler, on the exact line, as an
unused-binding warning — in output the pipeline captured, parsed for errors, and
discarded the warnings from. That is now a blocking check.

The completions were not clean either, and the dirt is the interesting part.
Run 12's reviewer wrote a suite that passed 20/20 — then its static review
invented a defect at a line number past the end of the file, and the retry
machinery destroyed the passing implementation on that phantom's authority.
Three guards came out of the incident: citations are now verified against the
file's actual line count, a FAIL verdict over a green run goes to a human
adjudication gate instead of a silent retry, and a reviewer test file that
does not even parse is charged to the harness, not the implementation. The
design phases taught their own lesson: iterating rejection notes rotated
defects for six rounds; handing the architect a corrected document and
demanding character-for-character transcription ended it in one.

**Run 14 — a different app, and another spec-shaped failure.** A separate spec
(DEV-566) on the ElectricSheep app: contain an MLX runtime error to the test
that triggers it, so one bad `float64` fixture call can no longer kill the
XCTest host and report a dozen unrelated tests as 0.000s failures. Its first
attempt failed in a way the model never caused — the spec omitted a
change-surface table, which silently disarmed the guard that hands the
implementer the files it may modify (DEV-492/DEV-571), so five attempts
hallucinated rewrites of an unrelated `ForcingStrategy.swift` instead of
touching the real code. Naming the change surface in the spec, plus a corrected
type inventory (DEV-534), fixed it: the re-run completed successfully, the
containment landing against a real `mlx-swift` dependency with the three
existing test files held as the regression contract.

**The pattern worth stating:** nearly every failure has been a *system* defect,
not a model-capability one. A gate that claimed a build succeeded when nothing
had compiled. A repair prompt telling the model its code "passes most tests"
about code that did not build. A reviewer's approval notes accepted by the API,
mirrored to the issue tracker, and read by no agent. Each was found by running
the thing end to end against a real compiler and reading what it actually said.

**Runs 17 to 49 — the pipeline turned on itself, then went back to Swift.**
After run 16 the target became this repository: specs that modify the daemon,
run in its own sandbox, land on a `pipeline/` branch. Every fix since is a
system defect found that way, and the kernel refactor
([CHANGELOG](CHANGELOG.md)) is their sum. Runs 31 and 39 are the exceptions
that matter — both went back to the Swift target on the Mac runner, and run 39
is the first time a suite this pipeline wrote and ran in Swift went green end
to end. Runs 42 to 49 are the v0.3.0 proving window: every target was Swift,
two runs delivered on their own, three were finished by hand, and every
failure was in the implementer or repair loop, none in serving. Read together
they are one gap, not eight (DEV-772).

| Run | What happened |
|----|----|
| 17 | **First self-delivery.** The pipeline changed its own daemon and delivered the branch with nobody editing the code (DEV-597, DEV-574). |
| 18–19 | Manifest mode regenerated existing files from priors: its path filter expected dicts and received dataclasses, so no file was ever fetched (DEV-604). Run 19's change-surface table was written as prose, matched zero rows, and silently disarmed every guard keyed on it (DEV-621). |
| 20 | Pipeline-written write guards landed on main (DEV-602); the sandbox could not import the repository's own package, so every attempt failed the same way regardless of the code (DEV-626). |
| 21 | An implementer prompt passed 1 MB into an HTTP 413 — per-section knobs that nothing summed (DEV-627); anchored edits failed byte-exact transcription of an 18-line anchor three retries running (DEV-635, DEV-638). |
| 23 | The reviewer wrote a file at the implementer's path and nothing objected: the collision guard from run 17's incident had shipped, and none of the sixteen write sites called it. This is the run that made the refactor a plan rather than a list. |
| 24 | The artifact ledger redirected the reviewer's write, visible on the gate — phase 1 proven. Three different models guessed a `src.` import root the sandbox does not have (DEV-644). |
| 25 | A transport failure was a no-verdict and charged nothing; a re-emitted stub was refused against the repository baseline; the synthesis corpus came from the ledger, not a directory walk — phase 2 proven. |
| 26 | A spec against the 320 KB daemon ran with no environment override for the first time, and synthesis merged six failed attempts into a passing one — phase 3 proven. |
| 28 | Synthesis was asked to re-emit a 145,825-character file inside a 32,000-token budget; 77 minutes later two stubs had been refused. The arithmetic is now checked before the call (DEV-649). |
| 29 | Five attempts, four agents, six distinct failure signatures for what were two defects; refused at DEV-649's guard. The run the invariance detector was built from (DEV-631). |
| 30 | **Delivered.** A pipeline-written change to its own placeholder-path guard (DEV-656) went from spec to branch end to end. |
| 31 | **Delivered.** Centipede logic core slice 7 on the Mac runner: one build-failure retry (rotated, only the cited file regenerated), 52 tests green, three files pushed — the proving run for phases 4–6 (DEV-666, DEV-667, DEV-668). It also found the coarse-key defect in DEV-672. |
| 32 | **Delivered by synthesis, landed by hand.** The DEV-660 import-root hint, self-target. The first attempt edited a base fetched from the Mac's stale clone and silently reverted DEV-672 with every new test green (DEV-674, fixed and redeployed mid-run; DEV-675 filed); two later attempts were lost to rejection notes that anchored on the prior artifact instead of HEAD, one to the planned-output check (DEV-677); every retry was rerouted to the same agent by the context fit check (DEV-676). Synthesis merged six attempts into the exact four edits; the full suite was run on the artifact before release. No delivery remote is configured for the self-target repo, so the branch was landed by hand. |
| 33 | **Cancel drill.** The DEV-661 spec cancelled from the CLI with the implementer's model call in flight: the spec went CANCELLED at once, the in-flight pass finished and was discarded, its gate was born cancelled, the next swap went through (DEV-583, DEV-493, DEV-567, DEV-582 proven). Three residuals filed (DEV-678, DEV-679, DEV-680). |
| 34 | **Delivered by synthesis, landed by hand.** The DEV-661 testability rule (a Python design's seams must import the code under test). The implementer did not emit the test file in five of six attempts, and on the sixth emitted it and dropped the module instead, every one rerouted to the same agent by the context fit check (DEV-676), so the invariance detector correctly saw one agent; synthesis produced the right symbols and eight passing tests but re-emitted the module whole. Landed as the spec's minimal edits. The new rule immediately bounced the seam tier's own fixture design for lacking an import line. |
| 35 | **Cancel drill.** The DEV-653 spec cancelled from the CLI with the implementer's model call in flight. The spec held CANCELLED, the in-flight pass finished and was discarded with nothing recorded (DEV-678), the epic got exactly one mirror note (DEV-679) carrying the reason, and the collapse landed resolution `Won't Do` with a `pipeline-failed` label whose note matched what was actually set (DEV-680, DEV-482). |
| 36 | **Delivered by synthesis, landed by hand.** DEV-653, a terminal spec status retires its open gates. Six implementer attempts on two agents (the fit check rerouted the third before it was ever called, DEV-676): the first emitted a new file as edit blocks, three carried the same omission (a `cancel_spec` adjustment the spec itself had got wrong), and two failed collection. The existing-tests guard (DEV-675) ran 687 repository tests beside the spec's ten on every attempt and the gate reported both counts; a targeted retry carried its uncited test file forward (DEV-677). Synthesis merged the six attempts into all four edits, with the full suite green. Delivery failed on a deploy-key permission (DEV-686), so the branch was landed by hand. Filed from the run: DEV-683, DEV-684, DEV-685. |
| 37 | **Cancelled — unimplementable, and that was the finding.** The DEV-681 overlay-ref spec. Its first design lacked the seams' import line and was bounced by the DEV-661 rule, proving that ticket. Then two structural defects surfaced: no agent's window holds the 356 KB daemon beside the protected context, so the architect designed without seeing a file it had to edit and silently omitted that edit (DEV-683); and the sandbox collected the workspace's own `test_runner.py` as a test module, so no attempt could ever pass (DEV-688, DEV-689). Cancelled after two attempts rather than burning the rotation on a failure no model could fix. It did prove DEV-676's `sole_fit`: `deep_implementer` was named the only agent whose window holds the prompt. |
| 38 | **Failed.** A self-target spec to record the overlay ref every sandbox was built from. Plan, clarification and design all approved first time; then three code-review rejections and a synthesis that was refused at DEV-649's own arithmetic guard for offering a fragment of the file it was asked to re-emit. No test ever ran. The guard built in run 28 stopped run 38 from shipping a stub — working as designed, and still a failed run. |
| 39 | **Delivered — the first Swift suite this pipeline has ever run to green.** Centipede logic core slice 8, wave progression, on the Mac runner. It earned it: the plan was rejected once, the design once, and code review **three times** (five rejected gate rows in the database, two of them DEV-684's duplicate synthetic gates), with rotation running `implementer` → `deep_implementer` → `moe_implementer` and never repeating an agent. Three pre-gate build checks; the second passed. Pushed to `pipeline/spec_a5b68678`. An earlier attempt at the same slice was cancelled (DEV-698). Its scare — six tests apparently deleted — was the Mac's clone being two slices behind origin, not data loss (DEV-701). The third rejection was also the release's last unmanufacturable proof: `implementer` and `moe_implementer` had produced the same coarse key, the retry loop called it invariant and handed off to synthesis at retry 2 of 5 (DEV-631, DEV-667), and the synthesis is what delivered. |
| 40 | **Delivered, landed by hand.** Count the test declarations an attempt adds, so a zero or negative delta is visible rather than inferred. Plan rejected once, design once, code review three times. The build check reported both populations separately — 14 new tests passing beside 5 failing, against 13 selected existing tests — which is the DEV-675 guard reading out loud. Landed as `cd3bd71c`; the self-target repo still has no delivery remote. |
| 41 | **Delivered — the v0.2.0 proving run, and the first time the pipeline amended green tests on purpose.** Centipede logic core slice 9 — proximity scoring for the spider, the spider eating mushrooms — on the Mac runner, 54 minutes end to end. Plan rejected once (the planner had substituted the test framework, DEV-709); design rejected three times — twice by the testability check, once by the reviewer — then approved with four conditions (DEV-546), all four honoured; implementer and reviewer each first attempt. The spec authorised a one-line change to two existing assertions and that is exactly what landed: two assertions changed, 81 lines appended, every delivered file grew, suite 57 → 64 green. First workload on the 64K / 46-layer architect (DEV-707): four passes, no abort. Pushed to `pipeline/spec_078b8056`. Filed from the run: DEV-709, DEV-710, DEV-711. |
| 42 | **Delivered.** Electric Sheep metrics-bridge dedup and loop cancel (DEV-592, DEV-593) on the Mac runner, 2026-09-18: five files to `pipeline/spec_a3f6c9e7`, all four new tests and the whole existing suite green in the VM; merged to ElectricSheep main by hand. The first run under the post-v0.2.0 pipeline shape. Two operator interventions were needed to finish it, both traced to the planner emitting bare filenames that nothing resolved (DEV-601, raised to High and fixed the same evening). Closed on its evidence: DEV-699, DEV-712, DEV-714, DEV-722. Filed: DEV-728, DEV-730. |
| 43 | **Failed at synthesis.** Electric Sheep audio-strike race (DEV-594, DEV-200, DEV-201). Plan rejected once for a one-letter typo in a new test path, which `_missing_planned_outputs` would have charged to the implementer (DEV-733); design approved with four conditions. Two implementer attempts, synthesis and its repair all died in the same six-line test helper the spec had left to the model; the production refactor was correct on attempt 0 and never broke. The retry-2 artifact was corrected by hand, verified in the VM, and merged as ElectricSheep main `ab3e7ec`. Filed: DEV-732 through DEV-738. |
| 44 | **Failed.** Electric Sheep audio lifecycle (DEV-595, DEV-207), the first run on llama-server v0.4.1 and the `--n-cpu-ffn` architect rung (DEV-744). Swift 6 actor isolation defeated all five implementers and synthesis: `@MainActor` referenced from nonisolated contexts, one annotation each, missed by every model (DEV-753). The repair round made it worse (6 → 36 diagnostics) and correctly rolled back. A cold SwiftPM resolve ate the whole 1200 s test budget on one attempt (DEV-752), and the Swift test counter read 12 snake_case tests as 0 (DEV-751). Serving evidence was clean: eight model loads, zero OOM, architect at 19 tok/s sustained. Filed: DEV-750 through DEV-753. |
| 45 | **Failed.** Centipede slice 9 re-run as a controlled old-binary/new-binary comparison. Three attempts on small ordinary defects, invariant guard to synthesis at 2 of 5, repair rolled back. The finding was in the harness: ANSI colour escapes in `swift_test` output blinded the diagnostic extractor, so the repair gate compared 0 → 0 and could never register an improvement on a colourised build (DEV-755, fixed the same day with synthesis and repair outputs now retained under `retry_history/`). Also found: three of four delivered-but-unmerged Centipede branches had decayed into pure deletions against main and were not merged (DEV-756). Filed: DEV-754, DEV-755, DEV-756. |
| 46 | **Failed at synthesis, and the cause was the operator.** Electric Sheep triple buffering, MTKView path only (DEV-590). The plan was approved with a condition to add a file to the implement phase, and an approval condition reaches the models, not the plan (DEV-546): the file was never editable, nobody was served it whole, and synthesis reconstructed it from a partial read and emitted `@ObservedObject` on a non-observable type. What the run did prove: the DEV-755 retention is live and showed the rollback was correct; the DEV-631 invariant guard fired on the right key; `glimmer_implementer` completed 16 K visible tokens with no 502 (DEV-747). Filed: DEV-757, DEV-758, DEV-759, DEV-760. |
| 47 | **Failed at synthesis; hand-delivered.** The same spec re-issued with a change-surface table and a `draw(in:)` criterion (DEV-761). Gates were clean first time. Two of three attempts were lost to an ambiguous SEARCH on a file with two byte-identical `#if os()` bodies, and the second never saw the first's feedback (DEV-763); the third and the repair both tripped on an unqualified static member, and the repair inverted the fix (DEV-764). Retry 1 was five small fixes from delivery: corrected by hand, 6/6 green in the VM, merged as ElectricSheep main `6506baf`. A 30 s tunnel flap had aborted the first submission outright (DEV-762). |
| 48 | **Failed at synthesis; hand-fixed to green, not merged.** Centipede renderer slice 1 (DEV-765): an offscreen Metal 3 renderer with pixel-asserted tests, `swift_test` on the host, built to avoid every cause behind 44 through 47. Sources compiled; 14 test-file errors (`throws` missing on `@Test` functions, a missing `Hashable`), and the repair round edited the renderer instead of the cited test file, 14 → 14 (DEV-767). `deep_implementer` lost retry 0 to a FILE marker used as an edit header (DEV-770). Shipped from it before the next run: Swift rules in every Swift prompt, a static-member precheck, and a cite-or-refuse repair round (DEV-764, DEV-767). |
| 49 | **Delivered — the v0.3.0 proving run, and the first autonomous delivery on llama-server v0.4.1.** The identical spec on the DEV-764/767 pipeline. `moe_implementer` at retry 3 compiled and passed on its first build; the reviewer re-ran 5 new and 20 existing tests green; release approved; four files pushed to `pipeline/spec_4baf2650` and merged to Centipede main `5185167` (+431/−0, five new tests). Retry 0 fell to DEV-770 again, fixed and deployed that afternoon. Closed on its evidence: DEV-744, DEV-765, DEV-769. |
| 50 | **Failed at synthesis.** Electric Sheep audio lifecycle (DEV-595/207) on the first run with the v0.4.0 Swift loop deployed (DEV-780). Retry 0 invented an API and used an iOS-only session on macOS; retry 1 was lost to the prompt's own `<complete file content>` placeholder written as line 1 (DEV-782); the invariant guard keyed on class+file ended the rotation at 2 of 5 (DEV-783); synthesis and repair fell to Electric Sheep's implicit default-MainActor isolation, which no precheck can see (DEV-784). |
| 51 | **Delivered — merged to Electric Sheep main `3829f66`.** The same spec with an actor-isolation contract written into it (DEV-785). Plan rejected once for backticked paths (DEV-786); design approved with two conditions; retry 0 compiled with the spec's five tests green and the reviewer's FAIL was **right** (Stop sent Play; observers discarded the lifecycle's action); retry 1 fixed it and broke the build on a missing `try`; retry 2 on `glimmer_implementer` went green on build and full suite. No isolation diagnostic on any attempt. Found: the gate said "inconclusive" over a 65-case xcodebuild run (DEV-787) and the DEV-603 quarantine misses a sibling suite in the same file. |
| 52 | **Failed at synthesis, 30 of 31 green.** Centipede renderer slice 2, the `Game` → `FrameSnapshot` adapter (DEV-788/789), the first run with implementer retrieval on. The source was right from retry 0; every loss was test-side or pipeline-side: a wrong count in the spec, a design seam that tested nothing and was copied by three attempts and synthesis, a retry that could not see the previous attempt's new files (DEV-790), a `#require` without `try` reported as a macro-expansion diagnostic nothing located (DEV-791), and no repair round on a located expectation failure (DEV-792). |
| 53 | **Delivered — merged to Centipede main `5c9fa53`.** The same slice on a hardened spec with DEV-791 live (DEV-793). Plan and design first try; retry 0 one test-setup mismatch; retry 1 lost to DEV-790's shape once more; retry 2 on `glimmer_implementer` green on build and 31 of 31. `CentipedeCore` now publishes `BoardSnapshot` with `Game` still internal, and `CentipedeRender` adapts it. |
| 54 | **Delivered — merged to Electric Sheep main `6070eb0`.** The audio headroom limiter (DEV-739/794): a tanh soft knee on the eight-mode sum, two insertions and one new XCTest file. Five attempts for a one-line reason: the spec's `< 1.0` bound is impossible in 32-bit float, and after the correction one retry lost an attempt to a gate note that named a file it wanted left alone. On the way it proved DEV-790 live (a one-line SEARCH/REPLACE on the previous attempt's new test file applied exact) and shipped DEV-792 (Swift near-misses now get their repair round). |
| 55 | **Delivered — merged to Electric Sheep main `80bcfce`, and the first Electric Sheep run green with no hand-written isolation contract.** MLX generation consumed inside `ModelContainer.perform` through a Foundation-only relay (DEV-605/806). Two build-failure retries on the new test file, both located and hinted, the second fixed by a one-line edit on a served prior-attempt file (DEV-790); the surviving diagnostic sent the design back to the architect at 2 of 5 (DEV-783) instead of synthesis; the revised design was approved with exact test bodies and the third attempt went green. DEV-753's acceptance, closing DEV-784 and DEV-778. |
| 56 | **Delivered, first attempt.** Electric Sheep: the MLX failure handler is scoped per test, so concurrent tests stop overwriting each other's handler (DEV-603). Merged to Electric Sheep main `1ae39e3`. The failure was a race on the shared handler's single slot, not an MLX trap, and re-measurement gave 8/8 green. |
| 57 | **Delivered by hand.** Centipede renderer slice 3: the shot and the poisoned mushroom reach the screen. It passed on the first implementer attempt, but both architect revision rounds went to a setup that needed no fixture (DEV-809). Delivery was refused as a "stale base" for a test the slice had legitimately renamed (DEV-810), so it was merged by hand as Centipede main `71de1f1`. |
| 58 | **Delivered, first implementer attempt.** Electric Sheep's immersive frame lifecycle in Apple's order, with a slot held for every committed frame. Merged to Electric Sheep main `a0f8811`. |
| 59 | **Delivered, first implementer attempt.** Electric Sheep: the metric cursor keeps working past 200 tokens (DEV-813). Merged to Electric Sheep main `3a34f5a`. |
| 60 | **Delivered.** Electric Sheep: the Intensity slider actually changes the hallucination (DEV-814). A tart guest refused the reviewer's worktree sync, and that red run was charged to the implementer, costing two attempts (DEV-816, DEV-817); `glimmer_implementer` delivered it. Merged to Electric Sheep main `69354ca`. |
| 61 | **Delivered.** Electric Sheep: the Metrics panel appears and counts every token (DEV-815). The design check misfired on enums nested in a class (DEV-822), and the rotation's fit check read an attempt's summed prompt tokens as one prompt, sending an 18K retry to `deep_implementer` (DEV-823). Merged to Electric Sheep main `116285d`. |
| 62 | **Delivered: the clean v0.5.0 proving run** (DEV-818 gate item 3). Electric Sheep: a late download-progress update cannot undo a finished load (DEV-824). Merged to Electric Sheep main `b7d026f`. |
| 63 | **Delivered, first implementer attempt.** Centipede: a public `Game` API another module can drive (DEV-825). Merged to Centipede main `e09322a`. |
| 64 | **Delivered, first implementer attempt.** Centipede: the frame carries the HUD, meaning score, lives, wave and game-over (DEV-826). The design check charged the new `hud` to two unrelated value types in the same file (DEV-828). Merged to Centipede main `9c4eaaa`. |
| 65 | **Delivered, first implementer attempt, with no revision round.** Centipede: a `GameSession` that turns one tick of player input into the next frame (DEV-827). Merged to Centipede main `56e5308`. |
| 66 | **Delivered: the first LLab run, first implementer attempt.** LLab: an unknown axiom is a reportable error, not a process exit (DEV-307), tested over Swift's C++ interop through a new SwiftPM harness (DEV-830). Both architect revision rounds went to Swift-only design checks applied to a C++ header (DEV-831). Hand-delivered, because LLab had no delivery remote yet, and merged to LLab main `c1a8354`. |
| 67 | **Delivered, with no failure at any stage.** LLab: the app loads its bundled `scene.usda` and reports where every scene came from (DEV-308). This was DEV-831's live proof. Hand-delivered and merged to LLab main `c1312a5`, together with a test that now asserts each load's source. |
| 68 | **Delivered on the third implementer attempt.** LLab: the USD parser rejects text that is not a scene and says why (DEV-832). The first two builds failed on a stray `#require` on a non-optional value; the repeat sent the design back to the architect, where the check read a string literal as a type comparison (DEV-833). The third attempt was given the verified test file in the gate note. Hand-delivered and merged to LLab main `fab96bb`, with a whitespace fix to the spec's list-indented code. LLab delivery was automated afterwards. |

No per-agent success rates appear here, on purpose: rotation is
failure-triggered, so an agent's position in it confounds its rate (DEV-530).
Every dispatch now records what preceded it and how the agent was assigned,
which is what a fair comparison needs; the comparison itself has not been run.

Every defect above is tracked, with the evidence that produced it, and the fix
is pinned by a regression test.

## API

The server exposes an OpenAI-compatible API. When `ADMIN_API_KEY` is set, every
endpoint except `/`, `/health`, and `/v1/models` requires an `X-Admin-Key`
header (or `Authorization: Bearer <key>`).

| Endpoint | Purpose |
|---|---|
| `GET /health` | Health check (`status`, `model_loaded`, `agents`) |
| `GET /v1/models` | List available agents |
| `POST /v1/chat/completions` | Chat completion (streaming/non-streaming) |
| `POST /v1/tools/search` | Web search |
| `POST /v1/tools/apple_deep_docs` | Apple Deep Docs MCP call |
| `POST /v1/autonomous/specs` | Submit a markdown spec |
| `GET /v1/autonomous/specs` | List recent specs |
| `GET /v1/autonomous/specs/{id}` | Spec details with gates and events |
| `GET /v1/autonomous/specs/{id}/events` | Event log for a spec |
| `POST /v1/autonomous/specs/{id}/cancel` | Cancel a running spec (DEV-583) |
| `POST /v1/admin/swap/reset` | Clear leaked in-flight reservations on the model server (DEV-583) |
| `GET /v1/autonomous/gates` | List open review gates |
| `GET /v1/autonomous/gates/{id}` | Gate detail |
| `POST /v1/autonomous/gates/{id}/respond` | Approve or reject a gate |
| `GET /v1/admin/metrics` | Request metrics |
| `GET /v1/admin/gpu_stats` | GPU sampler output |
| `GET /v1/admin/active_model` | Which model is currently loaded |

## Project Structure

PyPA `src` layout — three packages under `src/`, declared in
`pyproject.toml`. Run `pip install -e .` after `bin/setup.sh` to install
them into the venv.

```
coding-model-server/
├── pyproject.toml              # Package metadata, deps, console scripts
├── requirements.txt            # Thin `-e .` pointer (pyproject is the source of truth)
├── requirements-client.txt     # Thin `-e .[client]` pointer
├── AGENTS.md                   # Orientation for coding agents working on this repo
├── src/
│   ├── coding_model_server/     # FastAPI server + orchestrator daemon + shared modules
│   │   ├── server.py           #   FastAPI app assembly, CORS, router wiring
│   │   ├── routes/             #   Endpoints: chat, tools, autonomous, admin, meta
│   │   ├── config.py           #   Config: server settings; the interface to the two below
│   │   ├── roster.py           #   Model configs (with their measurements) and the agents
│   │   ├── agent_prompts.py    #   Interactive agents' prompts, tool reference, budget guidance
│   │   ├── llama_server.py     #   llama-server subprocess manager (VRAM coord)
│   │   ├── runtime.py          #   Shared singletons, auth, in-flight limits
│   │   ├── schemas.py          #   Pydantic request/response models
│   │   ├── orchestrator_daemon.py  # Autonomous mode: entry point and main loop (systemd)
│   │   ├── daemon/             #   The pipeline stages, layered (DEV-1007; see __init__.py)
│   │   ├── tool_handlers/      #   Tool dispatch, permissions, file ops, shell,
│   │   │                       #   safety gates — imported and RUN BY THE CLIENT
│   │   ├── tool_state.py       #   Permission mode, write counts, checkpoints
│   │   ├── web_search_service.py
│   │   ├── mcp_service.py      #   Apple Deep Docs MCP client (JSON-RPC handshake)
│   │   ├── streaming.py        #   SSE chunking, ThinkingStripper
│   │   ├── external_judges.py  #   Claude / Gemini call wrappers (client /review, scripts/eval_agents.py)
│   │   └── metrics.py          #   GPU sampler + request metrics
│   ├── coding_model_client/     # Modular chat client package
│   │   ├── main.py             #   Chat loop, startup
│   │   ├── __main__.py         #   `python -m coding_model_client` entry
│   │   ├── orchestrator.py     #   Agent loop, tool dispatch, continuation handling
│   │   ├── completion.py       #   SSE streaming, retries, history compression
│   │   ├── compaction.py       #   Context compaction
│   │   ├── commands.py         #   Slash command handlers
│   │   ├── review.py           #   /review multi-judge fan-out
│   │   ├── autonomous.py       #   `coding-model-autonomous` CLI entry
│   │   ├── services.py         #   Server-side service calls (web search, MCP)
│   │   ├── history.py          #   Session persistence
│   │   ├── config.py           #   Client-side configuration, constants
│   │   ├── models.py           #   Agent theme management
│   │   └── agentic/            #   Scratchpad, planner, budget, confidence
│   └── coding_model_autonomous/ # The pipeline: task store, kernel, agents
│       │                       #   ── store ──
│       ├── db.py               #   SQLite-backed task store (WAL, thread-safe)
│       ├── models.py           #   Pydantic models (Spec, Task, Gate, Event)
│       ├── schema.sql          #   DDL for specs, tasks, artifacts, gates, events
│       │                       #   ── kernel: the decisions (v0.2.0) ──
│       ├── workspace.py        #   Artifact ledger: the one door for artifact writes
│       ├── outcome.py          #   Failure classification and disposition
│       ├── context.py          #   One repository read per spec, one prompt budget
│       ├── retry_policy.py     #   What a retry preserves and wipes, and who retries
│       │                       #   ── agents and their inputs ──
│       ├── planner.py          #   Planner agent (spec → plan YAML or clarifications)
│       ├── settings.py         #   Every agent-layer knob: role agents, budgets, retries, modes
│       ├── prompts.py          #   The roles' system prompts
│       ├── _http.py            #   Transport to the inference server, and call_agent
│       ├── parsers.py          #   Parsers for the agents' <<<MARKER>>> responses
│       ├── messages.py         #   What each role is sent; design-sized budgets
│       ├── normalize.py        #   Deterministic fixes and scans on generated files
│       ├── executor.py         #   Re-exporting façade over the six modules above
│       ├── architect_tools.py  #   The architect's bounded, read-only tool loop
│       ├── plan_paths.py       #   Resolves the plan's phase paths against the target repo
│       ├── apply_edits.py      #   Applies anchored SEARCH/REPLACE edit blocks
│       │                       #   ── languages ──
│       ├── languages/          #   The one language detector, and a pack per language
│       │   ├── base.py         #     The pack interface: rules, prechecks, fixes, counting
│       │   ├── swift/          #     Swift: prechecks, prompt rules, fixes, test counting, SDK symbols
│       │   ├── python.py       #     Python: pytest counting, the seam-import rule
│       │   ├── javascript.py   #     JavaScript/TypeScript: package.json pinning
│       │   └── c_family.py     #     C, C++, Objective-C(++): detection
│       │                       #   ── guards ──
│       ├── design_testability.py  # Can each criterion of a design be tested as written?
│       ├── citations.py        #   Cited diagnostics in retries and repair; cite-or-refuse
│       │                       #   ── testing and delivery ──
│       ├── test_runner.py      #   Sandboxed test dispatch (bwrap+seccomp) and the Mac runner transport
│       ├── seccomp_filter.py   #   seccomp-BPF filter for sandboxed test runs
│       ├── gate_output.py      #   Renders a test run for a human gate
│       ├── delivery.py         #   Pushes a released spec to a pipeline/* branch of its repo
│       │                       #   ── Jira ──
│       ├── jira_client.py      #   Jira interface (FakeJiraClient + real Atlassian)
│       └── jira_sync.py        #   Bidirectional sync (SQLite ↔ Jira)
├── tests/                      # pytest suite (228 modules plus the seam tier; `pytest` from the repo root)
├── bin/                        # Entry-point scripts: setup.sh, start*.sh
├── scripts/                    # Operational scripts; every live one is listed in scripts/README.md
├── systemd/                    # Service units (use `python -m coding_model_server.X` ExecStart)
├── polkit/                     # polkit rule: sudo-free restart of the units (redeploy.sh)
├── git-server/                 # git-shell wrapper + pre-receive hook for pipeline attempt branches
├── tools/                      # llama-server binary + shared libs, appledeepdoc-mcp (gitignored — you supply them)
├── dashboard/                  # TypeScript React dashboard
├── mac_runner/                 # Swift/Xcode test runner service; deploys on the Mac, not here
├── docs/
│   ├── TUTORIAL.md             #   End-to-end pipeline tutorial
│   ├── PIPELINE.md             #   Pipeline state machine + failure routing (the map)
│   ├── EDITS.md                #   How the implementer's SEARCH/REPLACE edits apply
│   ├── SERVING.md              #   How the server swaps models on one GPU
│   ├── MAC_RUNNER.md           #   The Mac runner: install, update, the two-host deploy rule
│   ├── CONFIGURATION.md        #   Env vars, agent-config knobs, systemd
│   ├── SECURITY_MIGRATION.md   #   The loopback + admin-key hardening, and how to undo it
│   ├── specs/                  #   Specs the pipeline has been run against (author's projects)
│   └── designs/                #   Design proposals that preceded larger tickets
├── var/                        # Runtime state, git-ignored: tasks_db/, server_stats.csv
└── .archive/                   # Superseded backups, git-ignored
```

## License

[MIT](LICENSE) © Keith Merrill

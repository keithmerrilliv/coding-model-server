# Configuration Reference

## Environment Variables

Set in `~/.config/coding-model-server/.env` (preferred; keeps secrets out of the repo)
or in a repo-local `.env` for dev. Loaded by startup scripts and systemd units.

Defaults below are the **code** defaults (what you get with the var unset), not
whatever `.env.example` happens to ship.

### Server
| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `5000` | Server listen port |
| `HOST` | `127.0.0.1` | Server bind address. Set to `0.0.0.0` only if you need LAN access **and** have a strong `ADMIN_API_KEY`. |
| `ADMIN_API_KEY` | *(required)* | API key for authentication. The server refuses to start without it unless `CODING_MODEL_ALLOW_UNAUTH=1` is set. Accepted as `X-Admin-Key: <key>` or `Authorization: Bearer <key>`. |
| `CODING_MODEL_ALLOW_UNAUTH` | *(unset)* | Set to `1` to permit unauthenticated operation (local dev only — never on a LAN-exposed instance). |
| `CODING_MODEL_ENV_FILE` | *(unset)* | Override the .env path loaded by `bin/start.sh` / `bin/start-client.sh`. |
| `CODING_MODEL_ALLOW_UNSANDBOXED_TESTS` | *(unset)* | Set to `1` to run LLM-generated tests without the bubblewrap+seccomp sandbox. Not recommended — tests then execute with the orchestrator's own privileges. Install `bubblewrap` (`apt install bubblewrap`) instead. |
| `CODING_MODEL_CHAT_MAX_INFLIGHT` | `5` | Concurrent in-flight chat requests allowed against the single llama-server child. |
| `CODING_MODEL_ALLOW_EMPTY_COMPLETIONS` | *(unset)* | Set to `1` to restore the pre-DEV-617 behavior: a completion that spent tokens but has no visible content (reasoning-only response) returns an empty 200 instead of a distinguishable 502. |
| `CODING_MODEL_INTERNAL_HOST` | `127.0.0.1` | Host the orchestrator's internal calls bind to. Loopback by design. |
| `LLAMA_SERVER_REQUEST_TIMEOUT` | `2700` | Max seconds for a single llama-server inference call. Must be ≥ the longest `AUTONOMOUS_*_TIMEOUT` so the inner request doesn't fail before the outer role budget. |
| `ALLOW_REMOTE_EXEC_YOLO` | *(unset)* | Defense-in-depth: even in `PERMISSION_MODE=yolo`, `<<<REMOTE_EXEC>>>` shell commands still prompt unless this is set to `1`. Two opt-ins must compromise (yolo flag + this env) before LLM-emitted shell runs silently. |
| `EXTRA_AUTO_APPROVE_COMMANDS` | *(unset)* | CSV of extra base commands eligible for silent execution, for build tooling the built-in allow-list doesn't cover. See [Shell auto-approval](#shell-auto-approval). |
| `CORS_ORIGINS` | `localhost,127.0.0.1` | CSV of allowed CORS origins. Must include port (e.g. `http://localhost:3000`) for browser dashboards. `allow_credentials` is automatically disabled when `*` is in the list. |
| `INGEST_ALLOWED_DIR` | *(unset)* | Directory under which `/v1/memory/ingest` accepts paths (in addition to system temp). Realpath-resolved before the prefix check, so symlinks can't escape. |
| `MAC_RUNNER_URL` | `http://127.0.0.1:5050` | Where the orchestrator dispatches `swift_test` / `xcodebuild_test` jobs. Default assumes an SSH reverse tunnel from the Mac. |
| `MAC_RUNNER_API_KEY` | *(empty)* | Shared secret — must match `CODING_MODEL_RUNNER_API_KEY` in the Mac runner's `~/.config/coding-model-runner/.env`. |
| `MAC_RUNNER_HTTP_HEADROOM` | `360` | Seconds the HTTP call to the runner may run past the test timeout. The runner resolves packages before the test's own timeout starts, for up to its `CODING_MODEL_RUNNER_RESOLVE_TIMEOUT` (300). Raise this if that is raised; too little reads a slow run as an unreachable runner and dispatches it again. |
| `CODING_MODEL_SANDBOX_NODE_ROOT` | *(auto)* | Node install root bound into the test sandbox, so `node_test`/`jest`/`vitest` specs have a `node` on PATH. Usually required: the orchestrator's systemd PATH has no Node, and nvm installs it under `/home`, which the sandbox masks with tmpfs. |
| `CODING_MODEL_NPM_INSTALL_TIMEOUT` | `300` | Seconds allowed for the `jest`/`vitest` dependency-install phase. Budgeted separately from the test timeout — a cold React install fetches a few hundred MB. |
| `CODING_MODEL_MIN_COMPLETION_TOKENS` | `16` | Floor on the completion budget after the prompt is subtracted from the window. A request that cannot be given this many output tokens is refused up front instead of clamped to a stub the caller's parser then fails on (DEV-195). |
| `CODING_MODEL_MEMORY_COUNT_WARN` | `100000` | Memory-collection size at which the server logs a warning that retrieval quality and per-query scan cost are degrading. No automatic eviction (DEV-162). |
| `CODING_MODEL_MODELS_ROOT` | `~/.lmstudio/models` | Root the relative GGUF paths in `roster.py` resolve against, and where `scripts/download_models.py` puts its downloads. |
| `CODING_MODEL_POLL_ACCESS_LOG` | `/tmp/coding-model-poll-access.log` | Where the dashboard's ~1 Hz polls (`/health`, `/v1/admin/*`, the autonomous status reads) are logged instead of the main access log. Empty drops them silently. |
| `CODING_MODEL_REQUIRE_SECCOMP` | `0` | `1` makes a test dispatch refuse to run when the seccomp filter cannot be installed inside bubblewrap; the default warns and runs with bubblewrap alone. |
| `CODING_MODEL_WORKSPACE` | *(unset)* | Root the interactive client's file tools may write under. Unset means the repository root; set it when the client is used against another tree. |
| `CODING_MODEL_NPM_CACHE_DIR` | *(unset)* | Host directory bound in as npm's package cache. Unset means the cache lives on the sandbox's tmpfs and is discarded every run, so each spec re-downloads its tree. Setting it makes cold installs warm, at the cost of shared mutable state across specs. See [JS dependency provisioning](#js-dependency-provisioning). |

### Models
| Variable | Default | Description |
|----------|---------|-------------|
| `LLAMA_CACHE_RAM_MIB` | `32768` | llama-server's KV cache RAM budget. Bounded rather than unlimited because the large MoE models' CPU-resident expert weights already claim over 100 GB (DEV-408). |
| `LLAMA_SLOT_SAVE` | `1` | Persist slot KV across model swaps so a long prefill restores in seconds instead of minutes of recompute (DEV-393). `0` disables. |
| `LLAMA_SLOT_SAVE_MIN_TOKENS` | `8192` | Below this many cached tokens the save costs more than the recompute it avoids, so it is skipped. |
| `LLAMA_SLOT_SAVE_MAX_TOTAL_GIB` | `100` | Cap on the total size of saved slots on disk. |
| `LLAMA_ORPHAN_SLOT_REAP_S` | `120` | How long an in-flight reservation with no proxy executing behind it may persist before the swap guard reaps it as a leak (a request abandoned by a cancelled spec, DEV-582). Real work is never reaped. `coding-model-autonomous swap-reset` does it on demand (DEV-583). |
| `MODEL_N_THREADS` | `24` | CPU threads for token generation (physical cores) |
| `MODEL_N_THREADS_BATCH` | `32` | CPU threads for prompt prefill (all threads incl. HT) |
| `MODEL_PATH_*` | *(per-config)* | Override a model's GGUF path. One var per model config: `MODEL_PATH_35B`, `MODEL_PATH_27B`, `MODEL_PATH_27B_38`, `MODEL_PATH_30B_FAST`, `MODEL_PATH_80B_Q8`, `MODEL_PATH_FLASHNEXT`, `MODEL_PATH_ORNITH`, `MODEL_PATH_QWEN4` (the `implementer`; the first of its two shards), `MODEL_PATH_480B_ULTRA`. `MODEL_PATH_35B` is the eval-only `qwen36` since DEV-1033. |

`n_ctx`, `n_batch`, `n_ubatch`, `ngl` and the KV types are **not** env-tunable —
they are literals in each model config (see [Per-Model Configuration](#per-model-configuration)),
because every one of them is a VRAM-budget decision that has been measured.

### Client
| Variable | Default | Description |
|----------|---------|-------------|
| `CODING_MODEL_SERVER_IP` | `127.0.0.1` | Server IP address, for the interactive client and the autonomous CLI alike. Set it when the client runs on a different machine from the server. |
| `CODING_MODEL_SERVER_PORT` | `5000` | Server port used by the autonomous CLI. |
| `PERMISSION_MODE` | `default` | `default` / `acceptEdits` / `yolo` |
| `ALLOW_ALL` | *(unset)* | Legacy alias — equivalent to `PERMISSION_MODE=yolo`. |
| `ALLOW_SHELL_MODE` | `false` | Allow pipes, redirects, and shell features. **Off by default.** |
| `COMMAND_WHITELIST` | *(none)* | CSV of allowed commands (empty = all allowed) |
| `CODING_MODEL_WORKSPACE` | *(a fresh temp dir)* | Root the agent's file tools resolve relative paths against, and the only place `WRITE_FILE` / `EDIT_FILE` may write. Writes outside it are **refused in every permission mode, including `yolo`** — this is a hard gate, not a prompt. Shell commands also run with this as their CWD. Unset means a throwaway `coding-model-work-*` temp dir, so an unconfigured session cannot touch a real project. Change it at runtime with `/workspace <dir>`. The server checkout itself is permanently protected and can never be the workspace. |
| `CODING_MODEL_NATIVE_TOOLS` | *(unset)* | Set to `1` to send an OpenAI `tools` array (native function-calls for `remote_exec`) to agents that define a native-tools system prompt. Otherwise all tools are marker-based. |

| `CODING_MODEL_SERVER_URL` | `http://<CODING_MODEL_SERVER_IP>:<CODING_MODEL_SERVER_PORT>` | Overrides the whole base URL every interactive client and the autonomous CLI talk to — for tunnels and hostnames. |

### Memory / RAG
| Variable | Default | Description |
|----------|---------|-------------|
| `CODING_MODEL_MEMORY_DB` | `<repo>/var/memory_db` | ChromaDB persistence directory. |
| `MEMORY_RELEVANCE_THRESHOLD` | `0.52` | **Maximum cosine distance** for a memory to be injected into a chat request — a hit is kept when `distance <= threshold`, so RAISING this makes retrieval *looser*, not stricter. 0.52 since DEV-834: every replayed hit at or above it was off-topic. |
| `PDF_CHUNK_SIZE` | `1000` | Characters per chunk when ingesting a PDF. |
| `PDF_CHUNK_OVERLAP` | `200` | Overlap between PDF chunks. |
| `INGEST_MAX_FILE_SIZE` | `104857600` (100MB) | Per-file byte cap enforced by `/v1/memory/ingest`. `0` disables. |
| `APPLE_DEEP_DOCS_PATH` | *(unset → `tools/appledeepdoc-mcp`)* | Directory holding the Apple Deep Docs MCP server (`main.py` + `venv/`). |

### Autonomous mode (orchestrator)

**Roles and budgets**

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTONOMOUS_PLANNER_AGENT` | `dense_architect` | Agent that runs the spec → YAML planner step. |
| `AUTONOMOUS_ARCHITECT_AGENT` | `dense_architect` | Agent for the design phase. Production `.env` sets `qwen38_architect` (DEV-928, 2026-10-21); the planner stays on the default (DEV-735). |
| `AUTONOMOUS_ARCHITECT_WINDOW_FALLBACKS` | `qwen38_architect_160k,qwen38_architect_192k` | Larger-window agents the architect falls back to, in order, only when a design prompt does not fit its own window: the same Qwen3.8-27B at 160K and 192K (DEV-1008). Empty restores the DEV-927 refusal for any prompt the architect cannot hold. |
| `AUTONOMOUS_ARCHITECT_TOOLS` | `1` | Let the architect read repository files it was not served, with `<<<READ_FILE>>>` (DEV-714). Read-only, at most 3 rounds, capped by whatever the prompt budget leaves free. Set `0` to withdraw the offer. |
| `AUTONOMOUS_IMPLEMENTER_AGENT` | `implementer` | First-attempt implementer only when the architect makes **no** recommendation; in practice the recommendation wins (33 of 33 first picks from 2026-09-13 to 09-26). Do not set it to `deep_implementer`: it is the rotation's window fallback, not a first pick (DEV-821). |
| `AUTONOMOUS_REVIEWER_AGENT` | `deep_reviewer` | Reviewer agent. The entry is served by Qwen3.8-Flash-Next since DEV-935 (2026-10-21). |
| `AUTONOMOUS_SYNTHESIS_AGENT` | `synthesizer` | Agent for synthesis and its repair round. Its own roster entry, on the same model as `deep_reviewer` (DEV-900), so a repoint of one is a deliberate repoint of both. |
| `AUTONOMOUS_PLANNER_TIMEOUT` | `900` | Seconds. Must be ≤ `LLAMA_SERVER_REQUEST_TIMEOUT`. |
| `AUTONOMOUS_ARCHITECT_TIMEOUT` | `2700` | Seconds. |
| `AUTONOMOUS_IMPLEMENTER_TIMEOUT` | `1800` | Seconds. |
| `AUTONOMOUS_REVIEWER_TIMEOUT` | `2700` | Seconds. |
| `AUTONOMOUS_PLANNER_MAX_TOKENS` | `4000` | Token budget for planner output. |
| `AUTONOMOUS_ARCHITECT_MAX_TOKENS` | `8000` | Token budget for architect output. |
| `AUTONOMOUS_ARCHITECT_RETRY_MAX_TOKENS` | twice `AUTONOMOUS_ARCHITECT_MAX_TOKENS` | Token budget for an architect **rejection retry**. A retry reasons over the previous design and the feedback before re-deriving it, and reasoning shares the budget with the answer; run 46's first pass needed 4,879 tokens and its retry ran out at 10,000 (DEV-760). |
| `AUTONOMOUS_REVIEWER_MAX_TOKENS` | `16000` | Token budget for reviewer output. |
| `AUTONOMOUS_MAX_RETRIES` | `5` | Per-task budget of charged attempts (verdicts — section 6 of `docs/PIPELINE.md`). The implementer's exhaustion hands to synthesis, never straight to FAILED; no-verdict failures do not count against it. |

**Implementer sizing.** `AUTONOMOUS_IMPLEMENTER_MAX_TOKENS` (default `16000`) is a
floor, not the whole story — the real budget is computed per task from the file
count:

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTONOMOUS_IMPLEMENTER_MAX_TOKENS` | `16000` | Baseline token budget for implementer output. |
| `AUTONOMOUS_IMPLEMENTER_TOKENS_BASE` | `4000` | Fixed component of the computed budget. |
| `AUTONOMOUS_IMPLEMENTER_TOKENS_PER_FILE` | `1500` | Added per file in the design. |
| `AUTONOMOUS_IMPLEMENTER_MAX_TOKENS_CEILING` | `48000` | Hard cap on the computed budget. |
| `AUTONOMOUS_IMPLEMENTER_MODE` | `auto` | `auto` picks single-shot vs manifest+per-file based on file count. |
| `AUTONOMOUS_MANIFEST_FILE_THRESHOLD` | `8` | File count above which the implementer switches to manifest + per-file mode. |
| `AUTONOMOUS_MANIFEST_MAX_TOKENS` | `8000` | Token budget for the manifest pass. |
| `AUTONOMOUS_PER_FILE_MAX_TOKENS` | `16000` | Token budget per file in per-file mode. |

**Context stage** — the repository files a role is shown (`docs/PIPELINE.md`
section 8). Fetched once per spec from the Mac runner's read path and reused by
every role. The char knobs are each section's *preference*: since DEV-633 one
allocator sums every section against the window of the agent the prompt is
actually going to, hands them out in priority order (editable → protected →
prior artifacts) after reserving the completion and reasoning budget, and
trims the lowest-priority section when the sum does not fit. Raising one knob
therefore cannot buy another section room the window does not have. Files past
a ceiling — a section's own, or the aggregate — are named as "not shown"
rather than silently dropped, and a prompt that no window can hold even
stripped is refused before the call (a `prompt_too_large` no-verdict park)
instead of becoming a 413 at the model server.

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTONOMOUS_CONTEXT_REFRESH_SECONDS` | `600` | Age at which a context fetched at a symbolic `base_ref` (`main`, `HEAD`) is re-verified against the runner before the next role uses it. `0` re-verifies at every role boundary. A pinned commit is never re-verified. |
| `AUTONOMOUS_CONTEXT_FETCH_CHUNK` | `40` | Paths per runner read request; matches the runner's `CODING_MODEL_RUNNER_READ_MAX_PATHS`. Longer candidate lists are split, never truncated. |
| `AUTONOMOUS_EXISTING_FILES_MAX_CHARS` | `60000` | Preference for the editable-existing section — the declared modification set. First in the allocator's priority order, so it is the last section trimmed. |
| `AUTONOMOUS_PROTECTED_FILES_MAX_CHARS` | `60000` | Preference for the read-only protected section, every role. Separate from the knob above on purpose (DEV-627): raising one must not raise the other. |
| `AUTONOMOUS_PRIOR_ARTIFACTS_MAX_CHARS` | `300000` | Preference for the reviewer's implementation section and the synthesis attempt corpus. Last in priority order: an attempt is recoverable from the artifact ledger, repository context is not. |
| `AUTONOMOUS_PROMPT_CHARS_PER_TOKEN` | `3` | Divisor the allocator estimates tokens with. Deliberately below the ~3.3–3.8 real tokenizers average on source, so the estimate errs high — the safe direction for a fit check. |
| `AUTONOMOUS_PROMPT_HEADROOM` | `0.95` | Fraction of the window the input may claim once the completion and reasoning budgets are reserved. The margin for the estimate above being wrong on a prose-heavy prompt. |
| `AUTONOMOUS_MANIFEST_WHOLE_FILE_MAX_CHARS` | `40000` | Per-file mode refuses to regenerate an existing file larger than this whole; it must be edited instead (DEV-604). |
| `AUTONOMOUS_SYNTHESIS_EMIT_HEADROOM` | `0.8` | Share of the synthesis output budget the existing planned outputs may claim. Synthesis has no edit mode, so it must re-emit them whole; over this share the merge is refused before dispatch instead of returning a stub the shrink guard rejects (DEV-649). `0` disables the check. |

**Retries, rotation and invariance** — how the daemon decides whether trying
again can help (`docs/PIPELINE.md` sections 6 and 8):

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTONOMOUS_NO_VERDICT_CAP` | `5` | Consecutive no-verdict failures (transport, refusal, truncation, empty completion, outage) on one attempt before the task is parked behind an infrastructure gate. Per-class caps override it: a build-check runner outage parks after 3, a `prompt_too_large` after 1, a fetch-time outage never. |
| `AUTONOMOUS_INVARIANT_AGENTS` | `2` | Distinct agents that must produce the same coarse failure key (class, phase, file) before the rotation is cut short and the attempts go to synthesis (DEV-631). `0` disables and the full rotation is spent. |
| `AUTONOMOUS_IMPLEMENTER_PIN` | unset | **Measurement only.** A roster agent that makes every implementer attempt: the architect's recommendation, the rotation, the window filter, the random arm and difference injection are all off. A prompt that outgrows its window has no larger agent to go to, and its second identical failure goes to synthesis, as a sole fit's does. The daemon logs the pin at every start and refuses to start on a name the roster does not hold (DEV-989). Unset it when the measurement is done. |
| `AUTONOMOUS_ROTATION_RANDOM_FRACTION` | `0` | Fraction of implementer dispatches whose agent is drawn uniformly from the rotation instead of taken from failure history — decouples agent from attempt difficulty for the per-agent data (DEV-530). The assignment is recorded on the `attempt_planned` event either way. |
| `AUTONOMOUS_BUILD_FAILURE_ARCHITECT_THRESHOLD` | `1` | Consecutive implementer attempts a diagnostic — by exact text, class or named symbol (DEV-529) — must survive before the failure is routed to the architect instead of the implementer. |
| `AUTONOMOUS_TARGETED_RETRY_MAX_REPEATS` | `1` | Identical diagnostics across manifest-mode targeted retries before the retry widens to a full regeneration (DEV-434). |
| `AUTONOMOUS_PLAN_VALIDATION_MAX_ROUNDS` | `2` | Automatic replans a plan that fails validation may take before the spec fails. |
| `AUTONOMOUS_TESTABILITY_CHECK` | `1` | The design testability and completeness check between the architect and the design review. `0` disables it. |
| `AUTONOMOUS_TESTABILITY_CHECK_MAX_ROUNDS` | `2` | Architect revisions the check may force. |
| `AUTONOMOUS_SYNTHESIS_REPAIR_MIN_RATE` | `0.8` | Pass rate the synthesis merge must reach for one repair round to be worth a call. |
| `AUTONOMOUS_BUSY_WAIT_CAP` | `0` | Seconds to wait on `503 Retry-After` (another spec's generation holds the model) before giving up. `0` bounds the wait by the calling role's own timeout, which is the budget the task already has (DEV-491). |
| `AUTONOMOUS_MEMORY_ROLES` | *(empty)* | Comma-separated roles (`architect,implementer,reviewer,planner`) whose prompts get RAG retrieval from the memory store. Empty means no role does. |
| `AUTONOMOUS_MEMORY_LANGUAGES` | `swift,objective-c,objective-c++` | Comma-separated spec languages the retrieval corpus covers (DEV-657, DEV-781). A call retrieves only when BOTH its role and the spec's language opt in, so an Apple-documentation corpus is not queried for Python work. Names are normalised (`objc`, `Obj-C`, `objcpp` all count). The language is the plan's `language:` field; when the plan has none, the implement phase's file extensions decide (`.mm` → objective-c++, `.m` → objective-c, `.swift` → swift), and a spec with neither does not retrieve. |
| `AUTONOMOUS_MEMORY_FRAMEWORK_GATED_ROLES` | `implementer` | Comma-separated roles that retrieve only when the code they are shown imports a covered framework (DEV-924). A refinement of the opt-in, not an opt-in: the role must also be in `AUTONOMOUS_MEMORY_ROLES`. The imports are read from the source already in the prompt (the existing editable files, the read-only reference files and the design's code skeletons). A type name with a known prefix also counts when a compiler error quotes it or the spec or design names it and the code does not use it yet (`GCController` implies GameController), so a spec can adopt a framework nothing imports. The search is restricted to the frameworks found; a call with none records `no_covered_framework` and does not retrieve. A call that does retrieve also names the type names the spec and design write as code, the type names in the shown files and, on a retry, the types, members and messages in the previous build's errors; the server matches the names against page titles in those frameworks before the embedding search. The synthesis merge and its repair run under the `implementer` role and are gated with it. Empty lifts the gate. |
| `AUTONOMOUS_MEMORY_FRAMEWORKS` | `Metal,MetalKit,MetalFX,MetalPerformanceShaders,CompositorServices,RealityKit,ARKit,ModelIO,GameController,SwiftUI` | Comma-separated Apple frameworks the framework gate counts (DEV-924). Case-sensitive: each name is matched against import statements (Swift `import X`, `@testable import X`, `import struct X.Y`, `import X.Y`; Objective-C `#import <X/…>`, `#include <X/…>`, `@import X;`) and sent to the server as a filter on the corpus's `framework` metadata, so it must be spelled as the corpus has it. A framework is only ever implied by a prefix if it is in this list. Foundation, Swift, XCTest, Testing and PackageDescription are left out on purpose: nearly every file imports or implies them, so a gate on them is no gate. |
| `CODING_MODEL_POWERCAP_PATH` | `/sys/class/powercap/intel-rapl:0/energy_uj` | RAPL counter the dashboard's CPU-power panel reads (DEV-726). Root-only by default — that restriction is the PLATYPUS mitigation (CVE-2020-8694); `scripts/enable_rapl_reading.sh` grants it to one group. When unreadable the panel reports *unavailable*, never 0 W. |

**Guards on what an attempt may write** (`docs/PIPELINE.md` section 4):

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTONOMOUS_DIFF_BASED_EDITS` | `1` | Asks the implementer for anchored SEARCH/REPLACE edit blocks against existing files instead of whole-file re-emission (DEV-581). `0` restores whole-file re-emission. |
| `AUTONOMOUS_ALLOW_UNREAD_FILE_MODIFICATION` | `0` | `1` lets a plan proceed when a declared modification cannot be read at `base_ref`. The default fails the spec rather than let the implementer rewrite a file it has never seen (DEV-492). |
| `AUTONOMOUS_COLLISION_POLICY` | `rename` | What the artifact ledger does with a cross-role write at a path another role produced: `rename` (to `reviewer_<name>`) or `refuse`. |
| `AUTONOMOUS_SHRINK_REFUSE_RATIO` | `0.25` | A write under this fraction of the repository file's lines and declarations is refused as a suspected reconstruction. |
| `AUTONOMOUS_SHRINK_MIN_BASELINE_LINES` | `40` | Baselines smaller than this are never shrink-checked. |
| `AUTONOMOUS_BLOCK_ON_BUILD_WARNINGS` | `1` | Treat a blocking compiler warning (a defined-but-unused binding, unreachable code) as a failed attempt (DEV-547). `0` records them without blocking. |
| `AUTONOMOUS_DERIVE_ACTOR_ISOLATION` | `1` | When an `xcodebuild_test` spec does not declare `default_actor_isolation`, read `<scheme>.xcodeproj/project.pbxproj` at the spec's `base_ref` and apply the default-isolation Swift rules if the project sets `SWIFT_DEFAULT_ACTOR_ISOLATION = MainActor` (DEV-1047). A declared value is never overridden. `0` uses only what the spec declares. |
| `AUTONOMOUS_OVERLAY_FROM_WORKING_TREE` | *(unset)* | Self-target runs sandbox the *committed* `src/` (`git archive HEAD`), so editing the tree during a run is safe (DEV-654). `1` overlays the working tree instead — an explicit opt-in that a warning names. |
| `AUTONOMOUS_SELF_TARGET_EXISTING_TESTS` | `imports` | Which of this repository's own tests the self-target pre-gate check runs beside the spec's new tests (DEV-675): `imports` — every `tests/` file that imports an edited module; `all` — the whole `tests/` tree; `off` — only the spec's tests, as before. Existing tests run from the committed tree (`git archive HEAD`, everything but `src/`, which the overlay already carries; the working tree only under `AUTONOMOUS_OVERLAY_FROM_WORKING_TREE=1`), with the workspace's edits to tracked files outside `src/` shadowing it; a test file the spec itself modified runs only in its workspace version. A red existing test is a `tests_failed` verdict naming the test ids, charged before any human gate; the gate line and the `TEST_RAN` payload carry the new/existing counts. |

**Delivery** — pushing a delivered spec to a `pipeline/<spec>` branch:

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTONOMOUS_DELIVERY_REMOTES` | *(empty)* | `name=url` pairs, comma or whitespace separated, naming the remote each registered repo delivers to. Empty means delivery is skipped and nothing touches git. |
| `AUTONOMOUS_DELIVERY_SSH_KEY` | *(empty)* | Deploy-key path used for every delivery push. Empty runs git with ambient SSH. |
| `AUTONOMOUS_DELIVERY_SSH_KEY_<REPO>` | *(empty)* | Per-repository deploy key (GitHub binds a key to one repo): `<REPO>` is the repo name upper-cased with non-alphanumerics as `_`. Keep key files outside the config dir the unit marks inaccessible (DEV-597). |
| `AUTONOMOUS_DELIVERY_MAX_ATTEMPTS` | `3` | How many times a delivery cut off before any outcome (a restart mid-push) is started again before it is recorded as failed. A delivery that fails on its own is never retried; `coding-model-autonomous redeliver <spec_id>` delivers on demand. |

**Design review** (on by default — an extra review + revision loop between the
architect and the implementer):

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTONOMOUS_DESIGN_REVIEW` | `0` | Master switch. Off by default; set to `1` to have a reviewer critique each design before the design gate. |
| `AUTONOMOUS_DESIGN_REVIEW_AGENT` | `deep_reviewer` | Agent that reviews the architect's design. |
| `AUTONOMOUS_DESIGN_REVIEW_MAX_TOKENS` | `8000` | Token budget for the design review. |
| `AUTONOMOUS_DESIGN_REVIEW_MAX_REVISIONS` | `1` | How many times the architect may revise before escalating. |

**Parse retries** — an agent whose output doesn't parse (bad YAML, missing
markers) gets re-asked rather than failing the spec:

| Variable | Default |
|----------|---------|
| `AUTONOMOUS_PLANNER_PARSE_RETRIES` | `1` |
| `AUTONOMOUS_ARCHITECT_PARSE_RETRIES` | `2` |
| `AUTONOMOUS_REVIEWER_PARSE_RETRIES` | `1` |
| `AUTONOMOUS_PER_FILE_PARSE_RETRIES` | `2` |
| `AUTONOMOUS_MANIFEST_PARSE_RETRIES` | `2` |
| `AUTONOMOUS_CARRY_CITED_OUTPUTS` | `1` |
| `AUTONOMOUS_GATE_POLICY` | unset | `1` lets the gate policy (DEV-980) approve the plan and release gates its rules cover, recorded as `policy:<rule>@<version>`. Unset, the consequence tier is still computed and shown on the plan gate, and every gate waits for a person. |
| `AUTONOMOUS_GATE_POLICY_FILE` | `src/coding_model_autonomous/gate_policy.yaml` | The gate policy file: tier rules, the two rules, the audit sample and `release_repos`. A file that does not parse leaves every gate with a person. |
| `AUTONOMOUS_SPEND_CEILING_TOKENS` | unset | Default ceiling on a spec's total prompt plus completion tokens (DEV-973). Reaching it opens a `spend_ceiling` gate before the next task starts. Unset means no default. A ceiling set on the spec (`coding-model-autonomous ceiling <spec> --tokens N`) wins over this. |
| `AUTONOMOUS_SPEND_CEILING_MODEL_MINUTES` | unset | The same, in minutes of model time. Time waiting at a gate is not counted. |
| `AUTONOMOUS_FOLLOW_UP_FILES` | `2` |
| `AUTONOMOUS_COMPILE_FIX_FILES` | `2` | The compile-fix turn (DEV-1046). When an attempt's build fails on errors the compiler located in files the attempt wrote, each cited file is shown back to the same agent with the diagnostics and asked for again whole, and the build runs a second time before the attempt is charged. This is the most files one attempt may be asked to fix; more cited files than that, or none, and the attempt is charged as before. `0` turns the turn off. Not used in manifest mode. |

**Daemon and storage**

| Variable | Default | Description |
|----------|---------|-------------|
| `ORCHESTRATOR_POLL_INTERVAL` | `5` | Seconds between task-store polls. |
| `ORCHESTRATOR_LOG_LEVEL` | `INFO` | Daemon log level. |
| `CODING_MODEL_TASKS_DB` | `<repo>/var/tasks_db/tasks.sqlite` | SQLite task store. |
| `CODING_MODEL_TASKS_WORKSPACE` | `<repo>/var/tasks_db/specs` | Per-spec artifact workspace. |

### Phase b — adversarial test generation (REMOVED)

Removed in DEV-717 (2026-09-17). Over its whole life the stage ran 15
times and added **one** test: 9 runs returned nothing the parser
accepted and 5 hit a Gemini 503. It was the pipeline's only
external-API dependency in the autonomous path. The
`AUTONOMOUS_ADVERSARIAL_*` variables no longer do anything and can be
deleted from any `.env`.

The Gemini and Claude judges themselves remain — `/review` still uses
them (see below).

### `/review` fan-out

`/review` sends the uncommitted git diff to four judges in parallel: Claude,
Gemini, and two local agents. A judge whose key or SDK is missing is skipped.

| Variable | Default | Description |
|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | *(unset)* | Enables the Claude judge (and Phase b's Claude provider). |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | *(unset)* | Enables the Gemini judge (and Phase b's Gemini provider). |
| `REVIEW_CLAUDE_MODEL` | `claude-sonnet-4-6` | Claude model for the review judge. |
| `REVIEW_GEMINI_MODEL` | `gemini-3-pro` | Gemini model for the review judge. |
| `REVIEW_CODING_MODEL_REVIEWER_AGENT` | `implementer` | First local judge; a different model from the second. |
| `REVIEW_CODING_MODEL_DEEP_REVIEWER_AGENT` | `deep_reviewer` | Second local judge. |
| `REVIEW_TIMEOUT` | `120` | Seconds per judge. |
| `REVIEW_MAX_TOKENS` | `2000` | Output cap per judge. |
| `REVIEW_DIFF_MAX_BYTES` | `262144` | Diffs larger than this are rejected rather than truncated. |

### Jira sync (optional)

If `JIRA_URL` is set, review gates sync to a Jira board so you can approve from
anywhere (native email notifications). Without it the orchestrator falls back to
an in-memory `FakeJiraClient` and nothing external is touched.

| Variable | Default | Description |
|----------|---------|-------------|
| `JIRA_URL` | *(unset)* | Atlassian site URL. Enables the real client. |
| `JIRA_EMAIL` | *(unset)* | Account email for the API token. |
| `JIRA_API_TOKEN` | *(unset)* | API token. |
| `JIRA_PROJECT_KEY` | `AUTO` | Project key issues are created under. |
| `JIRA_SYNC_POLL_INTERVAL` | *(see `jira_sync.py`)* | Seconds between inbound-sync polls. |
| `JIRA_SYNC_BATCH_SIZE` | *(see `jira_sync.py`)* | Issues fetched per poll. |

**Contention.** The daemon's sync and any interactive session share one Atlassian
account and one concurrency budget. Running both at once makes API calls time out
on both sides, in clusters rather than evenly — that pattern is contention, not an
outage. A timed-out *write* may still have landed, so verify with a keyed read
before re-sending or you will file duplicates. Raising `JIRA_SYNC_POLL_INTERVAL`
gives an interactive session more room when you are working the board by hand.

### Dashboard (`scripts/serve_dashboard.py`)
| Variable | Default | Description |
|----------|---------|-------------|
| `CODING_MODEL_DASHBOARD_HOST` | `127.0.0.1` | Bind address for the static SPA server. Set `0.0.0.0` to opt in to LAN exposure (DEV-192). |
| `CODING_MODEL_DASHBOARD_PORT` | `3001` | Port. (Vite's dev server uses 3000.) |
| `CODING_MODEL_DASHBOARD_ROOT` | `<repo>/dashboard/dist` | Directory served. Must contain a built SPA (`npm run build`). |

### Mac runner (`mac_runner/`, runs on macOS)

Variables loaded from `~/.config/coding-model-runner/.env`.

| Variable | Default | Description |
|----------|---------|-------------|
| `CODING_MODEL_RUNNER_API_KEY` | *(required)* | Shared secret with the orchestrator's `MAC_RUNNER_API_KEY`. Runner refuses to start without it unless `CODING_MODEL_RUNNER_ALLOW_UNAUTH=1`. |
| `CODING_MODEL_RUNNER_HOST` | `127.0.0.1` | Bind address. Keep as loopback; use SSH reverse tunnel from the Linux box. |
| `CODING_MODEL_RUNNER_PORT` | `5050` | Bind port. |
| `CODING_MODEL_RUNNER_WORKTREE_ROOT` | `~/Library/Caches/coding-model-runner/worktrees` | Where per-spec git worktrees are materialized. |
| `CODING_MODEL_RUNNER_DERIVED_DATA` | `~/Library/Caches/coding-model-runner/DerivedData` | Shared xcodebuild DerivedData across runs (speeds up incremental builds). |
| `CODING_MODEL_RUNNER_REPOS_FILE` | `~/.config/coding-model-runner/repos.yml` | Symbolic-name → absolute-path map; the runner refuses any repo not listed here. |
| `CODING_MODEL_RUNNER_ENV_FILE` | *(unset)* | Override the .env path the runner loads. |
| `CODING_MODEL_RUNNER_ALLOW_UNAUTH` | *(unset)* | Set to `1` to let the runner start without an API key (dev only). |
| `CODING_MODEL_RUNNER_DEVICE_TESTS` | `0` | Set to `1` to accept device-leg requests: `xcodebuild_test` on the attached physical device, **unsandboxed**, with Metal API validation on. While it is off, every device request is refused and nothing runs. See [MAC_RUNNER.md](MAC_RUNNER.md#device-leg) (DEV-850). |

### Planner `test_strategy` block

The planner emits a `test_strategy` map that the daemon forwards to
`run_tests()` as keyword args. Keys:

| Key | Required? | Description |
|---|---|---|
| `framework` | yes | `pytest` \| `node_test` \| `jest` \| `vitest` \| `swift_test` \| `xcodebuild_test` |
| `required` | optional, default `true` | Whether a failing test blocks the review gate |
| `repo` | swift / xcode only | Symbolic repo name from `repos.yml` |
| `base_ref` | optional, default `HEAD` | Git ref to create the worktree from |
| `scheme` | xcodebuild only, required | Xcode scheme to test |
| `destination` | xcodebuild only | e.g. `platform=iOS Simulator,name=iPhone 15,OS=latest`. Defaults to `platform=macOS`. |
| `configuration` | optional | Xcode build configuration. Defaults to `Debug`. |
| `workspace` / `project` | optional | `.xcworkspace` / `.xcodeproj` path relative to worktree. Auto-detected if omitted. |
| `filter` | optional | `swift test --filter` regex or xcodebuild `-only-testing:` fragment |
| `device_destination` | xcodebuild only, optional | e.g. `platform=visionOS`. After the human approves the code and the reviewer's macOS run passes, the same tests run again on the attached device with Metal API validation on. The runner must also be opted in (`CODING_MODEL_RUNNER_DEVICE_TESTS=1`). An operator key: the spec's value survives the planner verbatim. See [MAC_RUNNER.md](MAC_RUNNER.md#device-leg) |

The Xcode path expects a project that is **committed to the repo** — the runner
only materializes a git worktree and applies patches; nothing regenerates an
`.xcodeproj` on the Mac side.

### JS dependency provisioning

There are two JavaScript paths, and they differ in exactly one way: whether the
spec is allowed to have dependencies.

| Framework | Dependencies | Network | Use for |
|---|---|---|---|
| `node_test` | none, ever | never | The default. Pure-logic cores testable with `node:test` + `node:assert`. |
| `vitest` / `jest` | installed per-spec | install phase only | Specs that genuinely need packages — React/JSX component tests above all. |

For `vitest`/`jest` the runner adds an install phase **before** the test run:

1. **Install phase** — `npm ci` (when the spec ships a lockfile) or `npm install`,
   inside bubblewrap with `--share-net`. This is the only part of the pipeline
   that may reach the network. Every other confinement still applies: `/home`
   and `/root` are tmpfs-masked, so the operator's `~/.npmrc` registry tokens,
   `~/.ssh` and `.env` files are invisible to it; only the spec directory is
   writable; the same seccomp denylist is loaded.
2. **Test phase** — the existing `--unshare-all` sandbox, no network, with
   `node_modules` already on disk.

**`--ignore-scripts` is passed unconditionally and there is no override.** npm
lifecycle hooks (`preinstall`/`install`/`postinstall`/`prepare`) are arbitrary
code execution chosen by whatever the model wrote into `package.json`, and they
would run at install time — while the network is open. A CLI flag also outranks
project config in npm's precedence chain, so a spec cannot re-enable them by
writing `ignore-scripts=false` into an `.npmrc` beside its `package.json`
(pinned by a test). The cost is packages needing a native build step
(node-gyp); React, react-dom, vitest, jest, jsdom and Testing Library are all
pure JS and unaffected.

**A spec on an existing repository runs in that repository (DEV-1019).** When
the `test_strategy` names a `repo` whose `AUTONOMOUS_DELIVERY_REMOTES` entry is
a local git directory (e.g. `/srv/git/<repo>.git`), both phases run in
`.repo_overlay/node_tree`: `git archive <base_ref>` of that repository, with
every workspace file written over it (paths in `protected_paths` keep the
base's content). The repository's own `package.json`, lockfile, test config and
unchanged modules are therefore present, and the whole suite runs. The test
output starts with a `[repo tree: <repo> at <ref> (<sha>)…]` line. Delivery is
unaffected: it takes its files from the recorded code artifacts, never from the
tree. A repo whose remote is a URL gets no tree, and its run sees only the
workspace, as before.

Prefer **vitest** for anything with JSX/TSX — its built-in esbuild transform
needs no babel or ts-jest configuration. Pair it with `environment: 'jsdom'`
in a `vitest.config.js` for component tests.

Specs should **not** hand-write a `package-lock.json`. A lockfile that
disagrees with `package.json` makes `npm ci` fail outright, which is the usual
outcome when a model authors both; with no lockfile the installer resolves
fresh. The planner prompt states this.

If `npm` hangs and the phase dies at `CODING_MODEL_NPM_INSTALL_TIMEOUT` with no
output, suspect DNS: on systemd-resolved hosts `/etc/resolv.conf` is a symlink
into `/run`, which the sandbox does not bind, so lookups fail `EAI_AGAIN`. The
runner binds the symlink's target for `--share-net` sandboxes to prevent this.

## Shell auto-approval

Unattended shell execution is gated by an **allow-list**, not a denylist. A
command runs without a prompt only when all of the following hold
(`src/coding_model_server/tool_handlers/safety.py`):

1. The permission mode allows it at all (`yolo` + `ALLOW_REMOTE_EXEC_YOLO=1`).
2. The command contains **no** shell metacharacters — `| & ; $ \` > < ( )` — any
   of which could chain or redirect past the check.
3. Its base binary is in one of:
   - `READONLY_COMMANDS` — `ls`, `cat`, `grep`, `rg`, `stat`, `jq`, `diff`, … (cannot mutate or reach the network)
   - `BUILD_TEST_COMMANDS` — `pytest`, `make`, `cmake`, `npm`, `cargo`, `go`, `swift`, `xcodebuild`, `ruff`, `mypy`, … (these *do* execute project code by design; general-purpose sinks like `python3 -c`, `node -e`, `bash -c` are deliberately absent)
   - `git`, restricted further to read-only subcommands (`status`, `log`, `diff`, `show`, `blame`, …; `push`/`reset`/`clean`/`checkout`/`rebase` are absent by design)
   - `EXTRA_AUTO_APPROVE_COMMANDS` (your additions)

Anything unrecognised prompts. The `DENY_RULES` and dangerous-pattern lists
(`rm -rf /`, `find / -delete`, fork bombs, raw block-device writes) still exist,
but they are a **backstop** — the allow-list is the security boundary. Nothing
executes silently on the strength of "the denylist didn't match".

## Per-Model Configuration

Each model is defined via `_create_model_config()` in
`src/coding_model_server/roster.py` (all the configs and the agent registry live
there, read through `Config` in `config.py`; `server.py` is app assembly only):

```python
_MY_MODEL = _create_model_config(
    'MODEL_PATH_ENV_VAR',           # Env var to override path
    '/path/to/model.gguf',          # Default model path
    n_gpu_layers,                    # Layers offloaded to GPU (positional)
    n_ctx=32768,                     # Context window size (positional)
    n_batch=2048,                    # Prompt processing batch size (positional)
    n_ubatch=512,                    # Physical micro-batch size for prefill
    type_k=8,                        # KV cache key type: 8=Q8_0, 2=Q4_0
    type_v=8,                        # KV cache value type: 8=Q8_0, 2=Q4_0
    repeat_penalty=1.15,             # Repetition penalty (lower = more code-friendly)
    repeat_last_n=256,               # Penalty window (tokens)
    cpu_moe=False,                   # Keep ALL MoE expert weights on CPU
    n_cpu_moe=None,                  # Keep only the first N layers' experts on CPU
    server_extra_args=None,          # Extra llama-server flags (list of strings)
    logit_bias=None,                 # Token bans: [[token_id, -100.0], ...]
    escape_in_prompt=None,           # {literal: replacement} rewritten in every prompt message (DEV-934)
    draft=None,                      # Speculative-decode draft model (dict)
    sampling=None,                   # {temperature, top_p, top_k, min_p, presence_penalty, frequency_penalty} (DEV-989)
)
```

`sampling` is a model's own sampling, normally its publisher's recommendation.
It **replaces** what the caller sends for that model: the pipeline sends
temperature 0.2 to every agent and `eval_agents.py` sends 0.0. So a model with
a `temperature` here is sampled even in an eval, and one eval run of it is a
single draw. Repeat the run before reading a result. An unknown key is
refused when the roster loads, rather than being silently ignored by
llama-server.

There is **no `backend` parameter** — every model runs on the `llama-server`
subprocess (port 8081, `tools/llama-server`). The in-process llama-cpp-python
backend was removed in April 2026.

### MoE expert offload (`cpu_moe` / `n_cpu_moe`)

For MoE models, `--cpu-moe` keeps expert weights on CPU while attention layers
go on GPU. This dramatically reduces per-layer VRAM cost, enabling near-max GPU
offload:

- Without expert offload: each GPU layer carries attention + expert weights (~1,500–1,700 MiB/layer)
- With `cpu_moe=True` (`--cpu-moe`): each GPU layer is attention only (~20–100 MiB/layer)

This is why Nemotron can run at ngl=52/52 with 1M context on an RTX 5080.

`n_cpu_moe=N` (`--n-cpu-moe N`) is the **partial** split: only the first N
layers' experts stay on CPU; the rest ride on the GPU. Lower N = more experts on
GPU = faster decode, bounded by VRAM (the KV cache competes for the same space).
It overrides `cpu_moe` when set. The three agents tuned this way
(`implementer` N=22, `fast_implementer` N=26, `ornith` N=20) each
traded context for decode throughput; the comment above each config records the
sweep that produced the number.

Tune with `scripts/sweep_cpu_moe.py`, which warms up and takes a median over
`--reps` — decode drifts upward ~15% over a session, so a single descending
sweep will systematically flatter whichever N it measures last.

### KV Cache Quantization

Controls VRAM usage for the attention cache:

| Type | Value | VRAM per token per layer | Use when |
|------|-------|--------------------------|----------|
| Q8_0 | `8` | ~1 byte | Plenty of VRAM, best quality |
| Q4_0 | `2` | ~0.5 bytes | VRAM-constrained, 2x context for same VRAM |

Q8_0 is the default and the preference wherever it fits: KV-quant noise produces
a diffuse quality degradation that is harder to manage than simply having less
context. Hybrid configs (Q8_0 keys + Q4_0 values) preserve attention precision
while saving VRAM.

### Speculative decoding

Two mechanisms, both optional:

- **MTP** (multi-token prediction): a model shipping a native MTP head plus
  `server_extra_args=['--spec-type', 'draft-mtp', '--spec-draft-n-max', '2']`.
  Used by `dense_architect` (Qwen3.6-27B-MTP), where it roughly
  doubles decode on a dense model that has ~24 of 64 layers on CPU. Lossless.
- **`draft=`**: a separate same-tokenizer draft model (`path`, `n_gpu_layers`,
  `n_ctx`, `cpu_moe`, `draft_max`, `draft_min`, `draft_p_min`). Wired but not
  currently used by any agent — measured on the 480B in May 2026 and it
  *regressed* decode ~18%, because CPU memory-bandwidth contention between the
  target's expert evaluation and the draft's full forward pass exceeded the
  spec-decode gain.

### VRAM Budget Guidelines

For an RTX 5080 (16,303 MiB):

- The loader refuses a **reload** only when free VRAM is below the agent's
  footprint as measured on its last successful load. `_VRAM_MARGIN_MIB`
  (500 MiB) on top of that is advisory: a load that fits but leaves less than
  the margin logs a warning and proceeds. It used to be a hard floor, and a
  config tuned so tight that it cleared the first load but not a reload bricked
  the server after the idle watchdog reaped the child — that happened at
  `implementer` `n_cpu_moe=18` and is why it moved to 20; DEV-940 moved it to
  22 for the swap cushion. See
  [SERVING.md](SERVING.md).
- Leave ~**1.4 GB** free in practice: that is the observed floor for a
  *model swap* (the incoming child allocates before the outgoing one has fully
  released).
- Each GPU layer costs model-dependent VRAM (check comments in model configs)
- KV cache scales linearly with `n_ctx` and `n_gpu_layers`
- Use `nvidia-smi` after loading to verify actual usage

### Repeat Penalty Tuning

| Setting | Value | Effect |
|---------|-------|--------|
| `repeat_penalty=1.15` | Default | Good for chat, can cause premature EOS on long code |
| `repeat_penalty=1.05` | Code-friendly | Better for large file writes, less repetition suppression |
| `repeat_last_n=256` | Default | Windowed penalty, prevents full-context penalty stacking |
| `repeat_last_n=-1` | Full context | Penalizes all prior tokens (can hurt long code output) |

## System Tuning (Optional)

For optimal inference performance on dedicated hardware. None of these are
automated by the repo — apply them by hand:

| Setting | Method | Effect |
|---------|--------|--------|
| CPU governor: `performance` | `cpupower frequency-set -g performance` | Prevents CPU frequency scaling |
| GPU persistence mode | `nvidia-smi -pm 1` | Faster model loading |
| THP: `always` | sysctl | Better memory access patterns |
| Swappiness: `10` | sysctl | Keeps model weights in RAM |
| RAM: XMP/EXPO enabled | BIOS | Full memory bandwidth |

## Session Storage

Sessions are stored in `~/.coding_model_sessions/`:

```
~/.coding_model_sessions/
├── default.json              # Default unnamed session
├── my_project.json           # Named session
└── metal_renderer.json       # Another named session
```

Each file contains:
```json
{
  "messages": [...],
  "last_agent": "implementer",
  "session_name": "my-project",
  "timestamp": "2026-03-31T20:00:00"
}
```

Legacy sessions (`~/.coding_model_chat_history*.json`) are auto-migrated on first startup.

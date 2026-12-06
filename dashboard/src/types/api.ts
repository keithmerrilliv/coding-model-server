export interface HealthResponse {
  status: string;
  model_loaded: boolean;
  agents: string[];
  timestamp: string;
}

export interface ModelInfo {
  id: string;
  object: string;
  created?: number;
  owned_by?: string;
  // Human-readable summary the server builds from the agent config
  // (model name + key params). Always present in current server
  // responses; optional here for older-server compatibility.
  description?: string;
}

export interface ModelListResponse {
  object: "list";
  data: ModelInfo[];
}

export interface Spec {
  id: string;
  title: string;
  source_md_path: string;
  normalized_yaml: string | null;
  status: string;
  jira_epic_key: string | null;
  created_at: string;
  updated_at: string;
}

export interface Gate {
  id: string;
  spec_id: string;
  task_id: string | null;
  gate_type: string;
  prompt_md: string;
  status: string;
  reviewer_decision: string | null;
  reviewer_notes: string | null;
  // Who answered (DEV-977): human | session | policy | script | pipeline | unknown.
  responded_by_kind: string | null;
  responded_by_name: string | null;
  jira_issue_key: string | null;
  created_at: string;
  responded_at: string | null;
}

export interface Task {
  id: string;
  spec_id: string;
  parent_id: string | null;
  agent: string;
  role: string;
  title: string;
  description: string | null;
  status: string;
  execution_target: string | null;
  jira_issue_key: string | null;
  started_at: string | null;
  completed_at: string | null;
  retry_count: number;
  created_at: string;
  updated_at: string;
}

export interface Event {
  id: number;
  spec_id: string;
  task_id: string | null;
  gate_id: string | null;
  kind: string;
  payload_json: string;
  created_at: string;
}

export interface SpecDetailResponse {
  spec: Spec;
  open_gates: Gate[];
  task_count: number;
  recent_events: Event[];
  // All tasks for the spec, including completed retries — used by the
  // execution-DAG renderer. Defaults to [] for older server versions.
  tasks?: Task[];
  // Every gate including closed ones — DAG needs decisions to draw
  // retry-loop edges. Defaults to [] for older server versions.
  all_gates?: Gate[];
}

export interface GateRespondRequest {
  decision: "approved" | "rejected";
  notes?: string;
  responded_by: { kind: "human" | "session" | "policy" | "script"; name: string };
}

export interface ApiResponse<T> {
  data?: T;
  error?: string;
}

export interface MetricBucket {
  t_offset: number;
  count: number;
  p50_ms: number | null;
  p95_ms: number | null;
  errors: number;
}

export interface EndpointMetric {
  method: string;
  path: string;
  subkey: string | null;
  total_count: number;
  last_seen_seconds_ago: number | null;
  window_count: number;
  buckets: MetricBucket[];
  // Cumulative per-category counts for non-2xx responses across the
  // entire endpoint lifetime (NOT windowed). Categories are stable
  // strings like "4xx_auth", "5xx_proxy_disconnected".
  error_breakdown: Record<string, number>;
  // DEV-504: requests started and not yet finished. Recorded at request
  // start, so a seven-minute generation shows as busy instead of the row
  // vanishing at the idle cutoff.
  in_flight: number;
  in_flight_oldest_seconds: number | null;
}

export interface MetricsResponse {
  now: string;
  window_seconds: number;
  endpoints: EndpointMetric[];
}

export interface GpuSample {
  t: string;
  util_gpu: number | null;
  util_mem: number | null;
  vram_used_mib: number | null;
  vram_total_mib: number | null;
  power_w: number | null;
  power_limit_w: number | null;
  clock_gr_mhz: number | null;
  clock_mem_mhz: number | null;
  temp_c: number | null;
  pstate: string | null;
}

export interface GpuStatsResponse {
  available: boolean;
  interval_s: number;
  power_limit_w: number | null;
  vram_total_mib: number | null;
  samples: GpuSample[];
}

export interface HostSample {
  t: string;
  /** Percent busy over the last interval. Null when /proc/stat was unreadable. */
  util_cpu: number | null;
  /** CPU PACKAGE watts. Null means NOT MEASURED — never render it as zero. */
  power_w: number | null;
  load1: number | null;
  load5: number | null;
  load15: number | null;
  /** Host memory from /proc/meminfo, MiB. All null when it was unreadable. */
  mem_total_mib: number | null;
  mem_available_mib: number | null;
  /** MemTotal − MemAvailable: page cache is NOT counted as used. */
  mem_used_mib: number | null;
  /** Cached + Buffers. On this host the mmapped model weights live here. */
  mem_cached_mib: number | null;
  mem_dirty_mib: number | null;
  swap_total_mib: number | null;
  swap_used_mib: number | null;
}

export interface HostStatsResponse {
  available: boolean;
  interval_s: number;
  cpu_count: number | null;
  /** Last MemTotal read, for the memory axis. Null until a sample has read it. */
  mem_total_mib: number | null;
  /** False when the RAPL counter is root-only, which is the default. */
  cpu_power_available: boolean;
  /** Why power is missing, shown to the reader instead of a fake number. */
  cpu_power_error: string | null;
  samples: HostSample[];
}

export interface ActiveModelDraft {
  path: string | null;
  basename: string | null;
  n_gpu_layers: number | null;
  n_ctx: number | null;
  cpu_moe: boolean;
}

export interface ActiveModelConfig {
  n_ctx: number | null;
  n_batch: number | null;
  n_ubatch: number | null;
  n_gpu_layers: number | null;
  cpu_moe: boolean;
  cache_type_k: string | null;
  cache_type_v: string | null;
  repeat_penalty: number | null;
  repeat_last_n: number | null;
  draft: ActiveModelDraft | null;
}

export interface ActiveModelResponse {
  running: boolean;
  // State machine for the llama-server child:
  // "idle" | "starting" | "running" | "stopping". `running` is `state === 'running'`
  // for backward compat; new UI should prefer `state` so it can render a
  // distinct "swap in progress" treatment.
  state: string;
  agent_id: string | null;
  model_path: string | null;
  model_basename: string | null;
  pid: number | null;
  idle_timeout_s: number;
  active_requests: number;
  last_request_seconds_ago: number | null;
  uptime_seconds: number | null;
  config: ActiveModelConfig | null;
  agent_description: string | null;
  agent_executor: boolean | null;
  available_agents: string[];
  chat_in_flight: number;
  chat_max_inflight: number;
}
// RAG retrieval telemetry (DEV-501). Outcomes are reported separately because
// "never ran" and "ran and correctly found nothing" both yield zero
// injections, and conflating them is how DEV-488 stayed hidden.
export type RagOutcome = 'skipped' | 'empty' | 'injected' | 'timeout' | 'error';

export interface RagEvent {
  t: string;
  outcome: RagOutcome;
  agent: string | null;
  query: string | null;
  hits: number | null;
  best_distance: number | null;
}

export interface RagStatsResponse {
  counts: Partial<Record<RagOutcome, number>>;
  attempted: number;
  injected: number;
  // null (not 0) when nothing was attempted — see the note above.
  hit_rate: number | null;
  recent: RagEvent[];
}

// Video (GoPro) pipeline snapshot (DEV-401). Mirrors the JSON that
// ~/Dev/video-pipeline writes, plus `active`/`stale_seconds`, which the server
// derives from the process table and the file's age.
export type VideoJobStatus =
  'pending' | 'running' | 'done' | 'failed' | 'skipped' | 'passthrough';

export interface VideoJob {
  key: string;
  source_dir: string;
  recording: string;
  chapters: number;
  input_bytes: number;
  duration_s: number | null;
  status: VideoJobStatus;
  stage: '' | 'merge' | 'verify' | 'transcode';
  progress: number;
  speed: number | null;
  output: string | null;
  output_bytes: number | null;
  started_at: number | null;
  finished_at: number | null;
  note: string;
}

export interface VideoEvent {
  t: number;
  level: 'info' | 'error';
  message: string;
}

export type VideoPipelineResponse =
  | { available: false; reason: string }
  | {
      available: true;
      active: boolean;
      stale_seconds: number;
      run_id: string;
      started_at: number;
      finished_at: number | null;
      root: string;
      out_root: string;
      transcode: 'hevc' | 'av1' | null;
      dry_run: boolean;
      summary: { counts: Partial<Record<VideoJobStatus, number>>; input_bytes: number; output_bytes: number };
      jobs: VideoJob[];
      events: VideoEvent[];
    };

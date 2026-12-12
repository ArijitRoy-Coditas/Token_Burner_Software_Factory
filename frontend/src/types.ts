// Shapes of the dashboard API (factory/dashboard/app.py, models_api.py; SPEC §6.9, §6.10, §6.14, §15).

export interface Task {
  id: string;
  title: string;
  status: string;
  builder_runs: number;
  review_rounds: number;
  branch: string | null;
  commit: string | null;
  reason?: string | null;
}

/** `/api/task`: one task's story (SPEC §23.31). */
export interface TaskDetail {
  task: Task;
  plan: { id: string; title: string; kind: string; description: string; files_hint: string[]; depends_on: string[];
          covers: string[]; check: string } | null;
  runs: {
    n: number; status: string | null; summary: string; files_changed: string[]; notes: string;
    checks_run: { command: string; exit_code: number | null }[];
    gate: { passed: boolean; checks: { name: string; passed: boolean; detail: string }[]; feedback: string } | null;
  }[];
  reviews: { n: number; verdict: string; issues: { severity: string; file: string | null; message: string }[] }[];
  problems: { ts: string; type: string; role: string | null; detail: string }[];
  transcripts: string[];
  changes: string;
}

export interface RunState {
  run_id: string;
  team: string;
  phase: string;
  station: string | null;
  current_task: string | null;
  tasks: Task[];
  tester: { status: string; files: number; ui_checks: number };
  tests: { baseline_passing: number; passing: number; total: number };
  hidden: { passing: number; total: number };
  commits: number;
  tokens: { in: number; out: number };
  cost_usd: number;
  budget_note?: string | null;
  rechecks?: number;
  final_gate_cycles: number;
  ci_fix_cycles: number;
  open_questions: string[];
  stuck_on: string | null;
  started_at: string;
  updated_at: string;
  live: boolean; // a `factory run` process holds the run lock now (SPEC §23.14)
}

export interface FactoryEvent {
  ts: string;
  type: string;
  station?: string | null;
  task?: string | null;
  role?: string | null;
  model?: string | null;
  tokens_in?: number | null;
  tokens_out?: number | null;
  detail?: Record<string, unknown>;
}

export interface EventsPage { events: FactoryEvent[]; next: number; total: number }

export interface Question {
  id: string;
  asked_at: string;
  station: string;
  question: string;
  options: string[];
  default: string;
  deadline: string;
}

/** One agent transcript file, `<role>-<ident>-<n>.jsonl` (SPEC §23.15). */
export interface TranscriptInfo { name: string; role: string; ident: string; n: number; size: number; mtime: number }

export interface ToolCall { id?: string; function?: { name?: string; arguments?: string } }

/** One transcript record: a chat message, redacted when written. */
export interface TranscriptRecord {
  role: string; // system | user | assistant | tool | unreadable
  content?: string | null;
  ts?: string;
  model?: string;
  reasoning?: string;
  tool_calls?: ToolCall[];
}

export interface TranscriptPage { records: TranscriptRecord[]; next: number; total: number }

/** `/api/repo-check`: what the New run path points at. */
export interface RepoCheck {
  state: "blank" | "missing" | "empty" | "git" | "github" | "not_git" | "not_dir" | "error";
  path?: string;
  files?: number | null;
  message: string;
}

export interface RunSummary { run_id: string; phase: string; started_at: string; updated_at: string }
export interface RunsResponse { runs: RunSummary[]; default: string | null }

export interface Launch {
  launch_id: string;
  status: "starting" | "started" | "exited";
  run_id: string | null;
  returncode: number | null;
  log_tail: string;
}

export interface ModelRow { name: string; id: string | null; context: number | null }
export interface Provider {
  name: string;
  type: string;
  base_url: string | null;
  api_key_env: string | null;
  key: { set: boolean; hint: string };
  models: ModelRow[];
}
export interface ModelsView {
  config_path: string;
  providers: Provider[];
  default: string | null;
  fallbacks: string[];
  roles: Record<string, string | null>;
  role_names: string[];
  presets: Record<string, { label: string; base_url: string }>;
  errors: string[];
}

export interface TaskLoops { id: string; title: string; status: string; builder_runs: number; review_rounds: number }
export interface RunReport {
  run_id: string;
  team: string;
  phase: string;
  started_at: string;
  ended_at: string | null;
  where: {
    slowest_stations: { station: string; duration_s: number }[];
    heaviest_roles: { role: string; tokens: number }[];
    long_tasks: TaskLoops[];
  };
  stations: {
    station: string; start: string; end: string | null; duration_s: number;
    model_calls: number; tokens_in: number; tokens_out: number; cost_usd: number;
  }[];
  roles: {
    role: string; model_calls: number; tokens_in: number; tokens_out: number; cost_usd: number;
    retries: number; fallbacks: number; tool_calls: number; tool_denials: number;
  }[];
  loops: {
    tasks: TaskLoops[]; final_gate_cycles: number; ci_fix_cycles: number;
    retries: number; fallbacks: number; tool_denials: number; questions: number;
  };
  totals: {
    tokens_in: number; tokens_out: number; cost_usd: number; model_calls: number;
    wall_s: number; active_s: number; commits: number; tests_baseline: number;
    tests_passing: number; tests_total: number; hidden_passing: number; hidden_total: number;
  };
}
export interface CompareRow {
  run_id: string; phase: string; started_at: string; tasks_merged: number; tasks_total: number;
  builder_runs: number; review_rounds: number; final_gate_cycles: number; retries: number;
  fallbacks: number; tool_denials: number; model_calls: number; tokens_in: number; tokens_out: number;
  cost_usd: number; wall_s: number; commits: number; tests_passing: number; tests_total: number;
}
export interface ReportResponse { report: RunReport; compare: CompareRow[] }

/** `/api/ticket`: the run's ticket and, once written, its acceptance criteria. */
export interface RunTicket {
  ticket: string;
  criteria: { id: string; type: string; statement: string }[];
}

/** `/api/qa`: the latest QA pass, or null before QA has run (SPEC §23.30). */
export interface QAReport {
  cycle: number;
  status: "done" | "invalid" | "skipped";
  note: string;
  results: { id: string; verdict: "pass" | "fail" | "not_testable"; evidence: string[]; expected: string; observed: string; reason: string }[];
  evidence: { id: string; action: string; criterion: string | null; expect: string; request: string; output: string }[];
}

/** `/api/bugs`: the run's bug book (SPEC §11.9). */
export interface BugBook {
  bugs: {
    id: string; criterion: string; title: string; expected: string; actual: string; status: string;
    found_in: number; reopens: number; task: string | null; ba_ruled: boolean; qa_reviewed: boolean;
    evidence: { id: string; request: string; output: string }[];
    history: { ts: string; who: string; action: string; note: string }[];
  }[];
}

/** `/api/result`: what a run delivered (SPEC §23.34). */
export interface RunResult {
  run_id: string; phase: string; branch: string; repo: string; in_source_repo: boolean; pr_url: string | null;
  commands: { checkout: string; diff: string };
  files: { path: string; status: string; added: number | null; removed: number | null }[];
  start_command: string | null;
  tests: { baseline_passing: number; passing: number; total: number };
  hidden: { passing: number; total: number };
  qa: { status: string; passed: number; total: number } | null;
  bugs: { total: number; open: number };
  preview: { running: boolean; url: string | null; command: string | null };
}

/** `/api/result/file`: one changed file. */
export interface ResultFile { path: string; diff: string; content: string; truncated: boolean; deleted: boolean }

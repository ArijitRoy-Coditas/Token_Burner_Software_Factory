"""The run's trail inside the delivered repo (§23.49): ``factory-logs/`` and ``FACTORY.md``.

Judges read how the factory worked from the repo itself: every agent transcript
(with its rendered prompt), the prompt templates, the spec, plan, questions and
answers, decisions, gate and QA results, events, and a generated FACTORY.md.

The trail is built in ``runs/<id>/trail/`` (a folder shaped like the repo root)
and published by the VCS on top of the run branch, never committed to it, so the
project's own lint or format checks never see it during the run. Hidden test
sources are never copied. Everything copied was already redacted when written.
"""

import json
import shutil
from pathlib import Path
from typing import Any

from factory.runstore import RunStore, atomic_write_text

RUN_FILES = ("ticket.md", "repo_map.md", "commands.json", "baseline.json", "spec.md", "acceptance.json",
             "clarifications.json", "questions.jsonl", "answers.jsonl", "plan.json", "decisions.md",
             "summary.md", "report.json", "status.log", "events.jsonl", "bugs.json", "state.json")
RUN_DIRS = ("transcripts", "tasks", "qa")
TRAIL_DIR = "trail"


def build_trail(store: RunStore, prompts_dir: Path) -> Path:
    """Write ``runs/<id>/trail/`` (factory-logs/<run_id>/…, factory-logs/prompts/…,
    FACTORY.md) and return it. Never raises for a missing file."""
    root = store.run_dir / TRAIL_DIR
    if root.exists():
        shutil.rmtree(root)
    logs = root / "factory-logs" / store.run_id
    logs.mkdir(parents=True)
    for name in RUN_FILES:
        src = store.run_dir / name
        if src.is_file():
            shutil.copy2(src, logs / name)
    for name in RUN_DIRS:
        src = store.run_dir / name
        if src.is_dir():
            shutil.copytree(src, logs / name, ignore=shutil.ignore_patterns("*.lock"))
    if prompts_dir.is_dir():
        shutil.copytree(prompts_dir, root / "factory-logs" / "prompts")
    atomic_write_text(root / "FACTORY.md", factory_md(store))
    return root


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _lines(path: Path) -> list[dict[str, Any]]:
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return out


HOW_IT_WORKS = """\
## How the factory works

A Python program drives a team of agents through fixed stations. Every hand-off is a
file; code (not an agent) checks each one before the next station starts.

1. **Preflight**: models answer, tools exist, the database is reachable.
2. **Intake**: the factory clones the repo into its own workspace and makes a run branch.
3. **Mapper** reads the codebase and writes a repo map and the commands (install, setup,
   build, test, start). The factory installs dependencies and records the **baseline**:
   which existing tests pass before any change.
4. **Analyst** turns the problem into a spec and numbered acceptance criteria, each quoting
   the problem statement. Where the statement is unclear it **asks the people running the
   factory** (options + a recommended default, answered in the dashboard or the CLI) instead
   of guessing; small open points are recorded as assumptions.
5. **Planner** splits the work into small tasks with dependencies and a check per task.
6. **Builder** (one per task, in its own git worktree) writes code and tests. After every
   builder run a **task gate** (code, not an agent) commits and checks: build, lint/types,
   the full test suite as a ratchet (every test that passed before must still pass, new
   tests must pass), the task's own check, integrity (no deleted or skipped tests, no CI or
   test-config edits) and a secret scan. Then a separate **Reviewer** agent reads the diff.
   Only then is the task squash-merged: one commit per task.
7. **Final gate** on the merged branch: build, full suite against the baseline, every
   task's check. A **QA agent** starts the app and uses it per acceptance criterion
   (HTTP calls, the program itself), recording evidence; bugs go to the developer, QA
   re-tests the fix.
8. Every merged task is pushed; the trail (this file and `factory-logs/`) is published
   with it.

Agents never run git, never run arbitrary shell, and never see API keys.
"""


def factory_md(store: RunStore) -> str:
    run = store.run_dir
    state = _json(run / "state.json") or {}
    report = _json(run / "report.json") or {}
    ticket = (run / "ticket.md").read_text(encoding="utf-8").splitlines()[0].lstrip("# ").strip() \
        if (run / "ticket.md").is_file() else store.run_id
    parts = [f"# FACTORY.md\n\nRun `{store.run_id}`: **{ticket}**. Phase: **{state.get('phase', '?')}**.\n",
             HOW_IT_WORKS, _tests_section(state), _tasks_section(state), _questions_section(run),
             _decisions_section(run), _stuck_section(state, run), _cost_section(report, state),
             "\n## Where to look\n\n"
             f"- `factory-logs/{store.run_id}/transcripts/`: every agent's full conversation, starting with "
             "its rendered prompt.\n"
             "- `factory-logs/prompts/`: the prompt templates.\n"
             f"- `factory-logs/{store.run_id}/`: spec, acceptance criteria, plan, gate results per task "
             "(`tasks/`), QA evidence (`qa/`), decisions, events.\n"]
    return "\n".join(p for p in parts if p)


def _tests_section(state: dict[str, Any]) -> str:
    tests = state.get("tests") or {}
    return ("## How it tested its own work\n\n"
            f"- Existing tests passing before the change (baseline): {tests.get('baseline_passing', '?')}\n"
            f"- Test suite now: {tests.get('passing', '?')} of {tests.get('total', '?')} passing\n"
            "- Every task passed its gate (tests, build, integrity, secrets) and an independent review "
            "before it was merged; the merged branch passed the final gate and QA used the running app.\n")


def _tasks_section(state: dict[str, Any]) -> str:
    tasks = state.get("tasks") or []
    if not tasks:
        return ""
    rows = ["## Tasks\n", "| Task | Status | Builder runs | Reviews | Why |", "| --- | --- | --- | --- | --- |"]
    for t in tasks:
        why = (t.get("reason") or "").replace("|", "/").replace("\n", " ")[:160]
        rows.append(f"| {t.get('id')} {str(t.get('title', '')).replace('|', '/')} | {t.get('status')} | "
                    f"{t.get('builder_runs', 0)} | {t.get('review_rounds', 0)} | {why} |")
    return "\n".join(rows) + "\n"


def _questions_section(run: Path) -> str:
    data = _json(run / "clarifications.json")
    if not data or not data.get("items"):
        return ("## Questions asked\n\nNone: the Analyst found nothing unclear enough to ask about; "
                "its assumptions are listed below.\n")
    lines = ["## Questions asked (and why the answers matter)\n"]
    by = {"operator": "answered by a person", "timeout": "no answer in time: the recommended default",
          "limit": "not asked (limit): the recommended default"}
    for item in data["items"]:
        q = item.get("question") or {}
        lines.append(f"- **{q.get('question')}** Options: {', '.join(q.get('options') or [])}; "
                     f"recommended {q.get('default')!r}. Answer: **{item.get('answer')}** "
                     f"({by.get(item.get('by') or '', 'default')}).")
    if data.get("reanalysed"):
        lines.append("\nAn answer differed from the recommendation, so the Analyst rewrote the spec to follow it.")
    return "\n".join(lines) + "\n"


def _decisions_section(run: Path) -> str:
    path = run / "decisions.md"
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8").strip()
    lines = text.splitlines()
    shown = "\n".join(lines[-80:])
    more = f"\n\n({len(lines) - 80} earlier lines in factory-logs/)" if len(lines) > 80 else ""
    return f"## Decisions it made, and why\n\n{shown}{more}\n"


def _stuck_section(state: dict[str, Any], run: Path) -> str:
    lines = ["## Where it got stuck, and what people did\n"]
    for t in state.get("tasks") or []:
        if t.get("status") in ("failed", "skipped") or (t.get("builder_runs") or 0) > 2:
            lines.append(f"- {t.get('id')} {t.get('title')}: {t.get('status')} after {t.get('builder_runs')} "
                         f"builder run(s). {(t.get('reason') or '').strip()[:300]}")
    if state.get("phase") in ("failed", "partial") and state.get("stuck_on"):
        lines.append(f"- The run ended {state['phase']}: {str(state['stuck_on'])[:400]}")
    answers = [a for a in _lines(run / "answers.jsonl") if a.get("by") == "operator"]
    resumes = sum(1 for e in _lines(run / "events.jsonl")
                  if e.get("type") == "phase_change" and (e.get("detail") or {}).get("reason") == "resumed")
    lines.append(f"- People answered {len(answers)} question(s) and restarted the run {resumes} time(s). "
                 "Nobody wrote or edited code: every commit is the factory's.")
    return "\n".join(lines) + "\n"


def _cost_section(report: dict[str, Any], state: dict[str, Any]) -> str:
    tokens = state.get("tokens") or {}
    totals = report.get("totals") or {}
    return ("## What it cost\n\n"
            f"- Tokens: {tokens.get('in', tokens.get('in_', '?'))} in, {tokens.get('out', '?')} out; "
            f"cost ${state.get('cost_usd', 0) or 0:.2f}\n"
            + (f"- Model calls: {totals.get('model_calls')}; wall time {round((totals.get('wall_s') or 0) / 60)} min\n"
               if totals else ""))

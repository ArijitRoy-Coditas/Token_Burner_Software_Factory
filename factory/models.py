"""Pydantic models for every file contract in SPEC §6, plus the validation
functions code runs on agent output: plan (§6.5), fix tasks (§11.7 step 7),
source quotes (§6.3) and review dependency decisions (§6.7).

Every model forbids unknown fields, so a misnamed field (``depends`` instead
of ``depends_on``) is reported to the agent instead of silently defaulting.
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema


class Contract(BaseModel):
    """Base for all file contracts."""

    model_config = ConfigDict(
        extra="forbid",
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
    )


# --- shared types ---------------------------------------------------------

Role = Literal["mapper", "analyst", "tester", "planner", "builder", "reviewer", "fixer"]
ROLES: tuple[str, ...] = get_args(Role)

RUN_ID_PATTERN = r"^\d{8}-\d{6}-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{4}$"
AC_ID_PATTERN = r"^AC-\d+$"
TASK_ID_PATTERN = r"^T\d+$"

AcId = Annotated[str, Field(pattern=AC_ID_PATTERN)]
TaskId = Annotated[str, Field(pattern=TASK_ID_PATTERN)]
NonEmpty = Annotated[str, Field(min_length=1)]


def _check_relpath(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not value.strip()
        or path.is_absolute()
        or value.startswith("\\")
        or re.match(r"^[A-Za-z]:", value)
        or ".." in path.parts
    ):
        raise ValueError(f"must be a relative path without '..': {value!r}")
    return value


RelPath = Annotated[str, AfterValidator(_check_relpath)]


def _duplicates(ids: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    dups: list[str] = []
    for i in ids:
        if i in seen and i not in dups:
            dups.append(i)
        seen.add(i)
    return dups


def _require_unique(ids: Iterable[str], what: str) -> None:
    dups = _duplicates(ids)
    if dups:
        raise ValueError(f"duplicate {what}: {', '.join(dups)}")


# --- §6.1 ticket.md metadata ----------------------------------------------


class TicketMeta(Contract):
    source: Literal["file", "github_issue"]
    source_ref: str
    received_at: datetime


# --- §6.2 repo_map.md and commands.json -----------------------------------

REPO_MAP_HEADINGS: tuple[str, ...] = (
    "# Repo map",
    "## Stack",
    "## Layout",
    "## Commands",
    "## Conventions",
    "## Rules",
    "## Key files",
    "## Test auth",
    "## Baseline",
)

Runner = Literal["pytest", "jest", "vitest", "maven", "gradle", "go", "generic"]
STANDARD_ENTRY_PATTERN = r"^[a-z0-9][a-z0-9-]*:(full|guidance)$"


def _top_headings(markdown: str) -> list[str]:
    """Level 1 and 2 headings, ignoring fenced code blocks."""
    headings: list[str] = []
    in_fence = False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and re.match(r"^#{1,2} \S", line):
            headings.append(line.rstrip())
    return headings


def _in_order(found: Sequence[str], required: Sequence[str]) -> bool:
    """True if every required heading appears in ``found``, in order. Extras are allowed."""
    remaining = iter(found)
    return all(any(heading == r for heading in remaining) for r in required)


def check_repo_map_headings(markdown: str) -> list[str]:
    """repo_map.md must contain the §6.2 headings, in order; extra headings are allowed."""
    found = _top_headings(markdown)
    if _in_order(found, REPO_MAP_HEADINGS):
        return []
    return [
        "repo_map_md must contain these headings in this order: "
        f"{list(REPO_MAP_HEADINGS)}; found: {found}"
    ]


class UiAuthCookie(Contract):
    kind: Literal["cookie"]
    name: NonEmpty
    value: str
    domain: NonEmpty


class UiAuthRoute(Contract):
    kind: Literal["route"]
    path: Annotated[str, Field(pattern=r"^/")]


class UiAuthEnv(Contract):
    kind: Literal["env"]
    vars: Annotated[dict[str, str], Field(min_length=1)]


UiAuth = Annotated[UiAuthCookie | UiAuthRoute | UiAuthEnv, Field(discriminator="kind")]


def _check_test_single(value: str | None) -> str | None:
    if value is not None and "{path}" not in value:
        raise ValueError("test_single must contain {path}")
    return value


def _check_regex(value: str | None) -> str | None:
    if value is not None:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"not a valid regex: {exc}") from exc
    return value


TestSingleCommand = Annotated[str | None, AfterValidator(_check_test_single)]
ReadyRegex = Annotated[str | None, AfterValidator(_check_regex)]


class Commands(Contract):
    """commands.json. The runner adapter owns ``test``/``test_single`` for known runners;
    code owns ``install`` (from lockfiles, run in order once per run, §10.5)."""

    install: list[NonEmpty] = []
    # Prepares what the tests and the app need, e.g. the repo's own database migration
    # (`npm --prefix server run migrate`). Code runs it before every test run and before
    # QA starts the app (§23.48). Idempotent by convention; Mapper-filled from repo evidence.
    setup: str | None = None
    build: str | None = None
    # The repo's type check (e.g. `pnpm typecheck`, `tsc --noEmit`): gated like lint, errors
    # may not increase from the baseline (§23.50).
    typecheck: str | None = None
    test: str | None = None
    test_single: TestSingleCommand = None
    lint: str | None = None
    start: str | None = None
    start_url: str | None = None
    start_ready_regex: ReadyRegex = None
    runner: Runner
    standards: list[Annotated[str, Field(pattern=STANDARD_ENTRY_PATTERN)]] = []
    ui_auth: UiAuth | None = None
    # The run started from an empty project (§23.17): commands are re-detected as
    # the Builder adds files, and the Builder declares dependencies in manifests.
    new_project: bool = False


# --- §6.3 spec.md and acceptance.json -------------------------------------

SPEC_HEADINGS: tuple[str, ...] = (
    "## Goal",
    "## Users and scenarios",
    "## Functional behaviour",
    "## API / data changes",
    "## UI changes",
    "## Rules that apply",
    "## Out of scope",
    "## Assumptions",
)

AcType = Literal["api", "ui", "logic", "non_functional"]
PLAN_COVERED_AC_TYPES: tuple[str, ...] = ("api", "logic", "ui")


def check_spec_headings(markdown: str) -> list[str]:
    """spec.md must have '# Spec: <title>' followed by the §6.3 sections, in order;
    extra headings are allowed."""
    found = _top_headings(markdown)
    titles = [i for i, h in enumerate(found) if re.match(r"^# Spec: \S", h)]
    if titles and _in_order(found[titles[0] + 1 :], SPEC_HEADINGS):
        return []
    return [
        "spec_md must have the heading '# Spec: <title>' followed by these "
        f"headings in this order: {list(SPEC_HEADINGS)}; found: {found}"
    ]


class AcceptanceCriterion(Contract):
    id: AcId
    statement: NonEmpty
    type: AcType
    source_quote: str | None
    how_to_verify: NonEmpty

    @model_validator(mode="after")
    def _quote_rules(self) -> "AcceptanceCriterion":
        if self.id == "AC-0":
            if self.type != "non_functional" or self.source_quote is not None:
                raise ValueError("AC-0 must have type 'non_functional' and source_quote null")
            return self
        if self.source_quote is None:
            raise ValueError(f"{self.id}: source_quote may be null only for AC-0")
        if self.source_quote is not None and not self.source_quote.strip():
            raise ValueError(f"{self.id}: source_quote must not be empty")
        return self


class Acceptance(Contract):
    criteria: Annotated[list[AcceptanceCriterion], Field(min_length=1)]

    @field_validator("criteria")
    @classmethod
    def _unique_ids(cls, criteria: list[AcceptanceCriterion]) -> list[AcceptanceCriterion]:
        _require_unique((c.id for c in criteria), "acceptance criterion ids")
        return criteria


def normalise_whitespace(text: str) -> str:
    return " ".join(text.split())


# A criterion may come from several places of the ticket (§23.44): its quote is
# then exact excerpts joined by an ellipsis. Each excerpt is checked on its own.
QUOTE_GAP = " … "
_QUOTE_GAP_RE = re.compile(r"\s*(?:\.{3,}|…)\s*")
MIN_EXCERPT_WORDS = 2
MAX_EXCERPTS = 8


def quote_excerpts(quote: str) -> list[str]:
    """The non-empty, whitespace-normalised parts of a quote between ellipses."""
    return [p for p in (normalise_whitespace(x) for x in _QUOTE_GAP_RE.split(quote)) if p]


def excerpt_in_ticket(excerpt: str, haystack: str) -> bool:
    """One part of a joined quote: at least two words, copied exactly."""
    return len(excerpt.split()) >= MIN_EXCERPT_WORDS and excerpt in haystack


def quote_in_ticket(quote: str, haystack: str) -> bool:
    """``haystack`` is the whitespace-normalised ticket. The whole quote is a
    substring, or every ellipsis-separated part of it is (at most 8 parts)."""
    quote = normalise_whitespace(quote)
    if quote and quote in haystack:
        return True
    parts = quote_excerpts(quote)
    return 0 < len(parts) <= MAX_EXCERPTS and all(excerpt_in_ticket(p, haystack) for p in parts)


def check_source_quotes(criteria: Iterable[AcceptanceCriterion], ticket_text: str) -> list[str]:
    """Each non-null source_quote must be a substring of the ticket after
    whitespace normalisation, or exact excerpts joined by ' … ' (§6.3, AC-3.3).
    Returns repair messages."""
    haystack = normalise_whitespace(ticket_text)
    errors: list[str] = []
    for c in criteria:
        if c.source_quote is not None and not quote_in_ticket(c.source_quote, haystack):
            errors.append(
                f"{c.id}: source_quote is not copied exactly from the ticket: {c.source_quote!r}"
            )
    return errors


# --- §6.4 hidden tests ----------------------------------------------------

Viewport = Literal["phone", "desktop"]
VIEWPORT_SIZES: dict[str, tuple[int, int]] = {"phone": (390, 844), "desktop": (1440, 900)}


class HiddenTestFile(Contract):
    target_path: RelPath
    stored_as: RelPath
    covers: Annotated[list[AcId], Field(min_length=1)]

    @model_validator(mode="after")
    def _stored_as_mirrors_target(self) -> "HiddenTestFile":
        if self.stored_as != f"files/{self.target_path}":
            raise ValueError(f"stored_as must be 'files/{self.target_path}', not {self.stored_as!r}")
        return self


class RedCheck(Contract):
    ran: bool = False
    unexpected_passes: list[str] = []
    broken: list[str] = []


class HiddenTestManifest(Contract):
    files: list[HiddenTestFile] = []
    red_check: RedCheck = Field(default_factory=RedCheck)

    @field_validator("files")
    @classmethod
    def _unique_targets(cls, files: list[HiddenTestFile]) -> list[HiddenTestFile]:
        _require_unique((f.target_path for f in files), "target_path")
        return files


# action -> (needs selector, needs value)
_STEP_NEEDS: dict[str, tuple[bool, bool]] = {
    "goto": (False, True),
    "click": (True, False),
    "fill": (True, True),
    "press": (False, True),
    "wait_for": (True, False),
}

# expectation type -> (needs selector, needs value)
_EXPECT_NEEDS: dict[str, tuple[bool, bool]] = {
    "visible": (True, False),
    "hidden": (True, False),
    "text": (True, True),
    "count": (True, True),
    "url": (False, True),
    "no_horizontal_scroll": (False, False),
    "no_console_errors": (False, False),
}


def _check_needs(kind: str, needs: tuple[bool, bool], selector: Any, value: Any) -> None:
    need_selector, need_value = needs
    if need_selector and not selector:
        raise ValueError(f"'{kind}' needs a selector")
    if need_value and value is None:
        raise ValueError(f"'{kind}' needs a value")


class UiStep(Contract):
    action: Literal["goto", "click", "fill", "press", "wait_for"]
    selector: str | None = None
    value: str | None = None

    @model_validator(mode="after")
    def _fields_for_action(self) -> "UiStep":
        _check_needs(self.action, _STEP_NEEDS[self.action], self.selector, self.value)
        return self


class UiExpectation(Contract):
    type: Literal[
        "visible", "hidden", "text", "count", "url", "no_horizontal_scroll", "no_console_errors"
    ]
    selector: str | None = None
    value: str | int | None = None

    @model_validator(mode="after")
    def _fields_for_type(self) -> "UiExpectation":
        _check_needs(self.type, _EXPECT_NEEDS[self.type], self.selector, self.value)
        if self.type == "count" and (not isinstance(self.value, int) or isinstance(self.value, bool)):
            raise ValueError("'count' needs an integer value")
        if self.type in ("text", "url") and not isinstance(self.value, str):
            raise ValueError(f"'{self.type}' needs a string value")
        return self


class UiCheck(Contract):
    id: Annotated[str, Field(pattern=r"^UI-\d+$")]
    covers: Annotated[list[AcId], Field(min_length=1)]
    path: Annotated[str, Field(pattern=r"^/")]
    viewports: Annotated[list[Viewport], Field(min_length=1)]
    steps: list[UiStep] = []
    expect: Annotated[list[UiExpectation], Field(min_length=1)]
    auth: bool = False

    @field_validator("viewports")
    @classmethod
    def _unique_viewports(cls, viewports: list[str]) -> list[str]:
        _require_unique(viewports, "viewports")
        return viewports


class UiChecks(Contract):
    checks: list[UiCheck] = []

    @field_validator("checks")
    @classmethod
    def _unique_ids(cls, checks: list[UiCheck]) -> list[UiCheck]:
        _require_unique((c.id for c in checks), "UI check ids")
        return checks


# --- §6.5 plan.json -------------------------------------------------------

TaskKind = Literal["contract", "feature", "test", "fix", "merge_fix"]
PLANNER_FORBIDDEN_KINDS: tuple[str, ...] = ("fix", "merge_fix")  # fixer and merge code only
TEST_ARG_PATTERN = r"[\w./@:\[\]#,=-]+"  # §10.2 test_single argument
CHECK_PATTERN = rf"^(?:build|test|lint|test_single:{TEST_ARG_PATTERN})$"
MAX_PLAN_TASKS = 12
MAX_FIX_TASKS_PER_CYCLE = 6
MAX_TOTAL_TASKS = 20


class Task(Contract):
    id: TaskId
    title: NonEmpty
    kind: TaskKind
    description: NonEmpty
    files_hint: list[str] = []
    depends_on: list[TaskId] = []
    covers: list[AcId] = []
    check: Annotated[str, Field(pattern=CHECK_PATTERN)]
    parallel_safe: bool = False


class Plan(Contract):
    tasks: list[Task]


def _task_number(task_id: str) -> int:
    return int(task_id[1:])


def find_cycle(tasks: Sequence[Task]) -> list[str] | None:
    """Return one dependency cycle as [a, b, ..., a], or None. Unknown ids are ignored."""
    deps = {t.id: [d for d in t.depends_on] for t in tasks}
    state: dict[str, int] = {}  # 1 = on stack, 2 = done
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for dep in deps.get(node, []):
            if dep not in deps:
                continue
            if state.get(dep) == 1:
                return stack[stack.index(dep) :] + [dep]
            if dep not in state and (cycle := visit(dep)):
                return cycle
        stack.pop()
        state[node] = 2
        return None

    for task_id in deps:
        if task_id not in state and (cycle := visit(task_id)):
            return cycle
    return None


def _ancestors(task_id: str, deps: Mapping[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    todo = list(deps.get(task_id, []))
    while todo:
        dep = todo.pop()
        if dep not in seen:
            seen.add(dep)
            todo.extend(deps.get(dep, []))
    return seen


def _check_dependencies(tasks: Sequence[Task], allowed: set[str], scope: str) -> list[str]:
    errors: list[str] = []
    for t in tasks:
        for dep in t.depends_on:
            if dep == t.id:
                errors.append(f"{t.id} depends on itself")
            elif dep not in allowed:
                errors.append(f"{t.id} depends on {dep}, which is not {scope}")
    cycle = find_cycle(tasks)
    if cycle:
        errors.append(f"dependency cycle: {' -> '.join(cycle)}")
    return errors


def validate_plan(
    plan: Plan, criteria: Acceptance | Sequence[AcceptanceCriterion]
) -> list[str]:
    """Code validation of plan.json (§6.5, AC-5.2). Returns repair messages."""
    if isinstance(criteria, Acceptance):
        criteria = criteria.criteria
    tasks = plan.tasks
    errors: list[str] = []
    if not 1 <= len(tasks) <= MAX_PLAN_TASKS:
        errors.append(f"plan must have 1 to {MAX_PLAN_TASKS} tasks, it has {len(tasks)}")
    dups = _duplicates(t.id for t in tasks)
    if dups:
        errors.append(f"duplicate task ids: {', '.join(dups)}")
    for t in tasks:
        if t.kind in PLANNER_FORBIDDEN_KINDS:
            errors.append(f"{t.id}: the planner may not create tasks of kind '{t.kind}'")
    errors += _check_dependencies(tasks, {t.id for t in tasks}, "a task in this plan")
    known = {c.id for c in criteria}
    for t in tasks:
        unknown = [ac for ac in t.covers if ac not in known]
        if unknown:
            errors.append(f"{t.id} covers {', '.join(unknown)}, not in acceptance.json")
    covered = {ac for t in tasks for ac in t.covers}
    for c in criteria:
        if c.type in PLAN_COVERED_AC_TYPES and c.id not in covered:
            errors.append(f"{c.id} ({c.type}) is not covered by any task")
    errors += _check_contract_rule(tasks)
    return errors


def _check_contract_rule(tasks: Sequence[Task]) -> list[str]:
    """If any task is a contract, every other task depends on it (directly or transitively)."""
    contracts = [t.id for t in tasks if t.kind == "contract"]
    if not contracts:
        return []
    deps = {t.id: list(t.depends_on) for t in tasks}
    errors: list[str] = []
    for t in tasks:
        if t.kind == "contract":
            continue
        missing = [c for c in contracts if c not in _ancestors(t.id, deps)]
        if missing:
            errors.append(f"{t.id} must depend on contract task {', '.join(missing)}")
    return errors


def validate_fix_tasks(new_tasks: Sequence[Task], existing_tasks: Sequence[Task]) -> list[str]:
    """Code validation of fixer output (§11.7 step 7). AC coverage is not required."""
    errors: list[str] = []
    if len(new_tasks) > MAX_FIX_TASKS_PER_CYCLE:
        errors.append(
            f"at most {MAX_FIX_TASKS_PER_CYCLE} fix tasks per cycle, got {len(new_tasks)}"
        )
    total = len(existing_tasks) + len(new_tasks)
    if total > MAX_TOTAL_TASKS:
        errors.append(f"at most {MAX_TOTAL_TASKS} tasks in total, this would make {total}")
    last = max((_task_number(t.id) for t in existing_tasks), default=0)
    expected = [f"T{last + i}" for i in range(1, len(new_tasks) + 1)]
    actual = [t.id for t in new_tasks]
    if actual != expected:
        errors.append(f"fix task ids must continue from T{last}: expected {expected}, got {actual}")
    for t in new_tasks:
        if t.kind != "fix":
            errors.append(f"{t.id} must have kind 'fix', not '{t.kind}'")
    errors += _check_dependencies(new_tasks, set(actual), "a new fix task")
    return errors


# --- §6.6 builder_report.json ---------------------------------------------


class CheckRun(Contract):
    command: str
    exit_code: int


class DependencyRequest(Contract):
    name: NonEmpty
    version: str | None = None
    installed: bool


class BuilderOutput(Contract):
    """The builder's ``finish`` arguments: §6.6 minus code-filled fields."""

    status: Literal["done", "blocked"]
    summary: str
    files_changed: list[str] = []
    tests_added: list[str] = []
    checks_run: list[CheckRun] = []
    notes: str = ""

    @model_validator(mode="after")
    def _blocked_needs_notes(self) -> "BuilderOutput":
        if self.status == "blocked" and not self.notes.strip():
            raise ValueError("status 'blocked' requires notes explaining why")
        return self


class BuilderReport(BuilderOutput):
    """builder_report.json: the builder output plus fields code fills in."""

    dependencies_requested: list[DependencyRequest] = []


# --- §6.7 review.json -----------------------------------------------------


class ReviewIssue(Contract):
    # §23.52: the Reviewer ranks each issue. P0 (must fix: crash, wrong result against an
    # acceptance criterion, real security hole) is the only blocking kind; P1 (should fix)
    # and P2 (note) are minor and never block a merge. When priority is given it decides
    # severity; an issue with only a severity keeps it.
    severity: Literal["blocking", "minor"] = "minor"
    priority: Literal["P0", "P1", "P2"] | None = None
    file: str | None = None
    line: Annotated[int, Field(ge=0)] | None = None
    rule: str | None = None
    message: NonEmpty
    # §23.51: the exact code line the issue is about (checked against the file), and a
    # concrete failure: the input or action and the wrong result it gives.
    quote: str | None = None
    failure: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _severity_from_priority(cls, data: object) -> object:
        if isinstance(data, dict) and isinstance(data.get("priority"), str):
            prio = data["priority"].strip().upper()
            if prio in ("P0", "P1", "P2"):
                data = {**data, "priority": prio, "severity": "blocking" if prio == "P0" else "minor"}
        return data

    def mentions(self, name: str) -> bool:
        """True if the exact package name appears as a whole word (case-insensitive):
        'zod' matches "remove zod." but not "zodiac", "zod-mini" or "@types/zod"."""
        text = " ".join(x for x in (self.message, self.rule, self.file) if x)
        pattern = rf"(?<![\w@/.-]){re.escape(name)}(?![\w@/-]|\.\w)"
        return re.search(pattern, text, re.IGNORECASE) is not None


class DependencyDecision(Contract):
    name: NonEmpty
    approved: bool
    reason: str = ""


class Review(Contract):
    verdict: Literal["approve", "changes"]
    issues: list[ReviewIssue] = []
    dependency_decisions: list[DependencyDecision] = []

    @model_validator(mode="after")
    def _verdict_rules(self) -> "Review":
        blocking = [i for i in self.issues if i.severity == "blocking"]
        errors: list[str] = []
        if self.verdict == "changes" and not blocking:
            errors.append("verdict 'changes' requires at least one blocking issue")
        if self.verdict == "approve" and blocking:
            errors.append(f"verdict 'approve' must have no blocking issues, found {len(blocking)}")
        for d in self.dependency_decisions:
            if d.approved:
                continue
            if self.verdict != "changes":
                errors.append(f"dependency '{d.name}' is rejected, so verdict must be 'changes'")
            if not any(i.mentions(d.name) for i in blocking):
                errors.append(f"rejected dependency '{d.name}' needs a blocking issue naming it")
        if errors:
            raise ValueError("; ".join(errors))
        return self


ReviewOutput = Review


def check_dependency_decisions(review: Review, installed: Iterable[str]) -> list[str]:
    """dependency_decisions must list every installed dependency (§6.7)."""
    decided = {d.name for d in review.dependency_decisions}
    return [
        f"dependency_decisions must include installed dependency '{name}'"
        for name in installed
        if name not in decided
    ]


# --- §6.8 gate results ----------------------------------------------------

HIDDEN_MESSAGE_MAX_CHARS = 300


class Finding(Contract):
    """One integrity violation, secrets finding or standards finding."""

    rule: str
    file: str
    line: int | None = None
    message: str = ""


class GateCheck(Contract):
    name: NonEmpty
    passed: bool
    duration_s: float | None = None
    passing: int | None = None
    total: int | None = None
    newly_failing: list[str] = []
    output_tail: str | None = None
    lost: list[str] = []
    violations: list[Finding] = []
    findings: list[Finding] = []
    blocked: list[Finding] = []
    warnings: list[Finding] = []


class InstalledDependency(Contract):
    name: NonEmpty
    version: str | None = None


class GateResult(Contract):
    """gate.json (task gate)."""

    passed: bool
    checks: list[GateCheck] = []
    dependencies_installed: list[InstalledDependency] = []
    feedback_for_builder: str = ""


class Baseline(Contract):
    """baseline.json (§11.2): what works before any change, so the gate can be a
    ratchet rather than demand all-green. Recorded once by the baseline station.

    ``passing_tests`` drives the subset rule; ``all_tests`` (every id seen, not
    just the green ones) lets the ratchet tell which tests a task *added* from
    ones that were already red at baseline. ``lint_error_count`` is used when the
    linter output is parsable, otherwise ``lint_exit_code`` (§11.2 lint rule).
    The generic runner has no per-test ids, so it records ``test_failure_count``
    (failures parsed from output) and falls back to ``test_exit_code``.
    """

    runner: Runner
    build_passed: bool | None = None  # None = no build command defined
    build_exit_code: int | None = None
    lint_error_count: int | None = None
    lint_exit_code: int | None = None
    passing_tests: list[str] = []
    all_tests: list[str] = []
    test_parsed: bool = False  # per-test ids were available (not the generic runner)
    test_failure_count: int | None = None
    test_exit_code: int | None = None
    head: str | None = None  # run-branch commit it was recorded at (new-project runs re-record, §23.17)


class HiddenTestResult(Contract):
    """Per hidden test. ``message`` is the JUnit message only, cut to 300 chars:
    hidden test source, stack traces and code frames never go in here."""

    name: str
    passed: bool
    message: str | None = None
    covers: list[AcId] = []
    file: str | None = None  # the hidden file's target_path (§23.28: maps a disputed test to its file)

    @field_validator("message")
    @classmethod
    def _truncate(cls, message: str | None) -> str | None:
        return None if message is None else message[:HIDDEN_MESSAGE_MAX_CHARS]


class A11yViolation(Contract):
    id: str
    impact: Literal["serious", "critical"]
    description: str = ""


class UiCheckResult(Contract):
    check_id: Annotated[str, Field(pattern=r"^UI-\d+$")]
    viewport: Viewport
    passed: bool
    failed_expectations: list[str] = []
    screenshot: str | None = None
    a11y_violations: list[A11yViolation] = []
    skipped: bool = False
    warning: str | None = None


class QAEvidence(Contract):
    """One action the QA agent took, recorded by code (never by the model, §23.30).
    ``expect`` is what the agent said it expected, written before the action ran."""

    id: Annotated[str, Field(pattern=r"^E\d+$")]
    action: Literal["start_app", "restart_app", "http_request", "call_function", "run_command"]
    criterion: AcId | None = None
    expect: str = ""
    request: str
    output: str  # the rendered result the model saw; verdicts are grounded in it


class QAVerdict(Contract):
    id: AcId
    verdict: Literal["pass", "fail", "not_testable"]
    evidence: list[str] = []
    expected: NonEmpty
    observed: str = ""
    reason: str = ""


class QAOutput(Contract):
    """The QA agent's finish: one verdict per acceptance criterion it checked."""

    results: list[QAVerdict] = []
    notes: str = ""


class QAReport(Contract):
    """qa/qa-<n>.json: the verdicts and every recorded action of one QA pass."""

    cycle: Annotated[int, Field(ge=1)]
    results: list[QAVerdict] = []
    evidence: list[QAEvidence] = []
    status: Literal["done", "invalid", "skipped"] = "done"
    note: str = ""

    def left_to_gates(self, required: Iterable[str], statements: Mapping[str, str]) -> set[str]:
        """Required criteria QA marked not_testable as "about the change, not behaviour"
        whose own statement is about tests or the code change (CHANGE_WORDS: test-first,
        coverage, which code was modified, the suite stays green): the test gates and
        review check those (§23.43). Only in a finished pass where QA passed at least
        one required criterion with evidence, so QA must have used the software, and
        it can never call a behaviour criterion untestable to get past it."""
        required = set(required)
        if self.status != "done":
            return set()
        if not any(r.verdict == "pass" and r.id in required for r in self.results):
            return set()
        return {r.id for r in self.results if r.id in required and r.verdict == "not_testable"
                and CHANGE_NOT_BEHAVIOUR in " ".join(r.reason.lower().split())
                and CHANGE_WORDS.search(statements.get(r.id, ""))}


CHANGE_NOT_BEHAVIOUR = "about the change"
CHANGE_WORDS = re.compile(
    r"\b(?:tests?|test suite|coverage|implementation|modif\w*|diffs?|commits?|refactor\w*|lint\w*|"
    r"changes only|touch(?:es)? only)\b", re.IGNORECASE)


class FinalGateResult(GateResult):
    """final_gate-<n>.json."""

    hidden_tests: list[HiddenTestResult] = []
    ui: list[UiCheckResult] = []
    qa: list[QAVerdict] = []  # §23.30: the QA agent's verdicts when qa.enabled
    advisory: list[str] = []  # rows reported but not deciding ``passed`` (hidden tests in QA advisory mode)


# --- §6.9 state.json ------------------------------------------------------

Phase = Literal[
    "preflight", "intake", "mapping", "analysing", "planning", "building",
    "final_gate", "shipping", "ci_wait", "done", "partial", "failed", "stopped",
]
TaskStatus = Literal[
    "pending", "running", "gate_failed", "in_review", "changes_requested",
    "approved", "merged", "failed", "skipped",
]
Count = Annotated[int, Field(ge=0)]


class TaskState(Contract):
    id: TaskId
    title: str
    status: TaskStatus = "pending"
    builder_runs: Count = 0
    review_rounds: Count = 0
    branch: str | None = None
    commit: str | None = None
    reason: str | None = None  # why it failed or was skipped (§23.31)


class TesterState(Contract):
    status: Literal["pending", "running", "done", "failed"] = "pending"
    files: Count = 0
    ui_checks: Count = 0


class SuiteCounts(Contract):
    baseline_passing: Count = 0
    passing: Count = 0
    total: Count = 0


class HiddenCounts(Contract):
    passing: Count = 0
    total: Count = 0


class TokenCounts(Contract):
    in_: Count = Field(default=0, alias="in")
    out: Count = 0


class RunState(Contract):
    run_id: Annotated[str, Field(pattern=RUN_ID_PATTERN)]
    team: str
    phase: Phase = "preflight"
    station: str | None = None
    current_task: str | None = None
    tasks: list[TaskState] = []
    tester: TesterState = Field(default_factory=TesterState)
    tests: SuiteCounts = Field(default_factory=SuiteCounts)
    hidden: HiddenCounts = Field(default_factory=HiddenCounts)
    commits: Count = 0
    tokens: TokenCounts = Field(default_factory=TokenCounts)
    cost_usd: Annotated[float, Field(ge=0)] = 0.0
    final_gate_cycles: Count = 0
    ci_fix_cycles: Count = 0
    open_questions: list[str] = []
    stuck_on: str | None = None
    budget_note: str | None = None  # "tokens at 95% of budget": information, never "stuck" (§23.38)
    # A re-check (§23.38) gets a fresh budget: tokens spent before it and its start time.
    rechecks: Count = 0
    budget_tokens_base: Count = 0
    budget_started_at: datetime | None = None
    pr_url: str | None = None  # where the delivered work can be reviewed (§23.34)
    started_at: datetime
    updated_at: datetime


# --- §6.10 events.jsonl ---------------------------------------------------

EventType = Literal[
    "phase_change", "model_call", "retry", "fallback", "tool_call", "tool_denied",
    "gate_result", "review", "dependency", "commit", "merge", "question", "answer",
    "decision", "budget_warning", "budget_exceeded", "error", "status_report",
]
EVENT_TYPES: tuple[str, ...] = get_args(EventType)


class Event(Contract):
    ts: datetime
    run_id: str
    station: str | None = None
    task: str | None = None
    role: str | None = None
    type: EventType
    model: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    detail: dict[str, Any] = {}


# --- §6.11 and §6.12 questions --------------------------------------------

Options = Annotated[list[NonEmpty], Field(min_length=2, max_length=3)]


def _check_options(options: list[str], default: str) -> None:
    _require_unique(options, "options")
    if default not in options:
        raise ValueError(f"default {default!r} must be one of the options {options}")


class Question(Contract):
    """An agent's blocking question (§6.12)."""

    question: NonEmpty
    options: Options
    default: str

    @model_validator(mode="after")
    def _default_in_options(self) -> "Question":
        _check_options(self.options, self.default)
        return self


class QuestionRecord(Contract):
    """One line of questions.jsonl."""

    id: Annotated[str, Field(pattern=r"^Q\d+$")]
    asked_at: datetime
    station: str
    question: NonEmpty
    options: Options
    default: str
    deadline: datetime

    @model_validator(mode="after")
    def _default_in_options(self) -> "QuestionRecord":
        _check_options(self.options, self.default)
        return self


class AnswerRecord(Contract):
    """One line of answers.jsonl."""

    id: Annotated[str, Field(pattern=r"^Q\d+$")]
    answer: str
    by: Literal["operator", "timeout"]
    at: datetime


class Clarification(Contract):
    """One Analyst question and what became of it (``clarifications.json``, §16)."""

    question: Question
    id: Annotated[str, Field(pattern=r"^Q\d+$")] | None = None  # None: not posted (yet, or over the cap)
    answer: str | None = None
    by: Literal["operator", "timeout", "limit"] | None = None

    @property
    def changed(self) -> bool:
        """A person chose something other than the Analyst's recommended default."""
        return self.answer is not None and self.answer != self.question.default


class Clarifications(Contract):
    """``clarifications.json``: the Analyst's questions for the operator (§16, §23.45).
    ``reanalysed`` once the Analyst rewrote the spec with the answers; ``applied``
    once spec.md carries the Clarifications section. Both make resume idempotent."""

    items: list[Clarification]
    reanalysed: bool = False
    applied: bool = False


GITHUB_FULL_NAME = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"


class GitHubSource(Contract):
    """``<source clone>/.git/factory-github.json``, written by ``setup_source``
    (§13, §23.46): a run on that clone pushes and opens its PR on GitHub."""

    upstream: Annotated[str, Field(pattern=GITHUB_FULL_NAME)]  # owner/repo the work is for
    push_repo: Annotated[str, Field(pattern=GITHUB_FULL_NAME)]  # where run branches are pushed
    forked: bool
    base_branch: NonEmpty  # the run branch starts here; PRs target it
    login: NonEmpty  # the GitHub account the token belongs to


# --- §6.12 agent output models (``finish`` arguments) ---------------------


class MapperCommands(Contract):
    """The part of commands.json the Mapper fills. test/test_single: generic runner only."""

    setup: str | None = None
    build: str | None = None
    typecheck: str | None = None
    lint: str | None = None
    start: str | None = None
    start_url: str | None = None
    start_ready_regex: ReadyRegex = None
    ui_auth: UiAuth | None = None
    test: str | None = None
    test_single: TestSingleCommand = None

    @field_validator("ui_auth", mode="before")
    @classmethod
    def _no_ui_auth(cls, value: Any) -> Any:
        # The map's prose label is not an authentication strategy.
        if value in ("none found", "None", "null") or value == {"kind": "none"}:
            return None
        return value


MAPPER_COMMANDS_JSON_MAX_CHARS = 8192
ANALYST_ACCEPTANCE_JSON_MAX_CHARS = 65536
ANALYST_QUESTION_JSON_MAX_CHARS = 8192
JSON_FIELD_MAX_DEPTH = 16


def decode_json_field(value: Any, *, expected: type, max_chars: int, field: str,
                      max_depth: int = JSON_FIELD_MAX_DEPTH) -> Any:
    """Opt-in repair for a structured finish field that a model sent as a
    JSON-encoded string (observed live on NVIDIA Nemotron: Mapper ``commands``,
    Analyst ``acceptance``). Non-strings pass through unchanged. A string is
    decoded once, only if it is at most ``max_chars``, valid JSON (no duplicate
    keys, no NaN/Infinity), nested at most ``max_depth`` deep and of the
    ``expected`` JSON type (dict or list); anything else raises ValueError so
    pydantic reports a validation failure. The result still goes through the
    field's full model validation. Never Python literal syntax."""
    if not isinstance(value, str):
        return value
    kind = "an object" if expected is dict else "an array"
    if len(value) > max_chars:
        raise ValueError(f"{field} as a string must be at most {max_chars} characters")

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise ValueError(f"{field} JSON has duplicate keys")
        return dict(pairs)

    def no_constant(name: str) -> Any:
        raise ValueError(f"{field} JSON has the non-standard constant {name}")

    try:
        decoded = json.loads(value, object_pairs_hook=no_duplicates, parse_constant=no_constant)
    except RecursionError:
        raise ValueError(f"{field} JSON is nested too deeply") from None
    except ValueError as exc:  # JSONDecodeError and the hook errors
        raise ValueError(f"{field} must be {kind} (a JSON string did not decode: {exc})") from None
    if not isinstance(decoded, expected):
        raise ValueError(f"{field} must be {kind}, not a JSON string holding a {type(decoded).__name__}")
    if _json_depth(decoded) > max_depth:
        raise ValueError(f"{field} JSON is nested more than {max_depth} levels deep")
    return decoded


def _json_depth(value: Any) -> int:
    """Nesting depth of decoded JSON, iteratively (no recursion limit)."""
    deepest, stack = 0, [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, (dict, list)):
            deepest = max(deepest, depth)
            stack.extend((child, depth + 1) for child in (node.values() if isinstance(node, dict) else node))
    return deepest


class MapperOutput(Contract):
    repo_map_md: NonEmpty
    commands: MapperCommands = Field(default_factory=MapperCommands)
    notes: str = ""

    @field_validator("commands", mode="before")
    @classmethod
    def _commands_json_string(cls, value: Any) -> Any:
        return decode_json_field(value, expected=dict, max_chars=MAPPER_COMMANDS_JSON_MAX_CHARS,
                                 field="commands")

    @field_validator("repo_map_md")
    @classmethod
    def _headings(cls, md: str) -> str:
        errors = check_repo_map_headings(md)
        if errors:
            raise ValueError(errors[0])
        return md


def _askable(item: Any) -> "Question | None":
    """A question the operator can answer, repaired where the intent is clear, else None."""
    if not isinstance(item, dict):
        return None
    options = [o.strip() for o in item.get("options") or [] if isinstance(o, str) and o.strip()]
    default = item.get("default")
    default = default.strip() if isinstance(default, str) else ""
    match = next((o for o in options if o.lower() == default.lower()), None)
    if match is None and options:
        match = options[0] if not default else None
    if match is not None and len(options) > 3:
        options = [match, *[o for o in options if o != match][:2]]
    try:
        return Question.model_validate({**item, "options": list(dict.fromkeys(options)), "default": match})
    except ValueError:
        return None


class AnalystOutput(Contract):
    spec_md: NonEmpty
    acceptance: Annotated[list[AcceptanceCriterion], Field(min_length=1)]
    assumptions: list[str] = []
    # Questions for the people running the factory instead of assumptions (§16, §23.45).
    questions: list[Question] = []
    # The older single question: still accepted, folded into ``questions``, not offered.
    blocking_question: SkipJsonSchema[Question | None] = None

    @field_validator("questions", mode="before")
    @classmethod
    def _questions_json_string(cls, value: Any) -> Any:
        """``None``/"None"/"null" mean no questions; a string must be a JSON array.
        Questions are optional, so one that cannot be asked never fails the whole
        output: obvious slips are fixed (default differing only in case, more than
        3 options) and the rest are dropped (§23.45)."""
        if value is None or value in ("None", "null", ""):
            return []
        if isinstance(value, dict):  # one question sent bare
            value = [value]
        value = decode_json_field(value, expected=list, max_chars=ANALYST_QUESTION_JSON_MAX_CHARS * 4,
                                  field="questions")
        return [q for q in (_askable(item) for item in value) if q is not None] if isinstance(value, list) else value

    @model_validator(mode="after")
    def _fold_blocking_question(self) -> "AnalystOutput":
        q = self.blocking_question
        if q is not None and all(normalise_whitespace(q.question) != normalise_whitespace(x.question)
                                 for x in self.questions):
            self.questions = [*self.questions, q]
        return self

    @model_validator(mode="before")
    @classmethod
    def _fill_missing_ids(cls, data: Any) -> Any:
        """Criteria without an ``id`` get the next free ``AC-<n>`` in list order:
        weak models drop ids, and inventing them is not the model's job (§23.13).
        An ``acceptance`` sent as a JSON-encoded array string is decoded first
        (bounded, once; see ``decode_json_field``). A missing ``acceptance``
        stays missing and fails validation."""
        if isinstance(data, dict) and "acceptance" in data:
            data = {**data, "acceptance": decode_json_field(
                data["acceptance"], expected=list, max_chars=ANALYST_ACCEPTANCE_JSON_MAX_CHARS,
                field="acceptance")}
        if not isinstance(data, dict) or not isinstance(data.get("acceptance"), list):
            return data
        items = data["acceptance"]
        used = {i.get("id") for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)}
        n, filled = 0, []
        for item in items:
            if isinstance(item, dict) and not item.get("id"):
                n += 1
                while f"AC-{n}" in used:
                    n += 1
                item = {**item, "id": f"AC-{n}"}
                used.add(item["id"])
            filled.append(item)
        return {**data, "acceptance": filled}

    @field_validator("blocking_question", mode="before")
    @classmethod
    def _question_json_string(cls, value: Any) -> Any:
        """Explicit ``"None"``/``"null"`` mean no question; any other string must
        be a JSON-encoded object (bounded, once). No other literal syntax."""
        if value in ("None", "null"):
            return None
        return decode_json_field(value, expected=dict, max_chars=ANALYST_QUESTION_JSON_MAX_CHARS,
                                 field="blocking_question")

    @field_validator("spec_md")
    @classmethod
    def _headings(cls, md: str) -> str:
        errors = check_spec_headings(md)
        if errors:
            raise ValueError(errors[0])
        return md

    @field_validator("acceptance")
    @classmethod
    def _criteria(cls, criteria: list[AcceptanceCriterion]) -> list[AcceptanceCriterion]:
        _require_unique((c.id for c in criteria), "acceptance criterion ids")
        if any(c.id == "AC-0" for c in criteria):
            raise ValueError("do not include AC-0: the factory adds it")
        return criteria


class TesterFile(Contract):
    target_path: RelPath
    covers: Annotated[list[AcId], Field(min_length=1)]


class TesterOutput(Contract):
    files: list[TesterFile] = []
    ui_checks: list[UiCheck] = []
    notes: str = ""


TESTER_COMPACT_MAX_FILES = 6
TESTER_COMPACT_SOURCE_MAX_CHARS = 32768
TESTER_COMPACT_FILES_JSON_MAX_CHARS = TESTER_COMPACT_MAX_FILES * TESTER_COMPACT_SOURCE_MAX_CHARS + 8192


class TesterCompactFile(Contract):
    """One hidden test returned inline by the compact Tester (§23.26)."""
    target_path: RelPath
    # Put the short required metadata before the potentially long source field.
    covers: Annotated[list[AcId], Field(min_length=1)]
    source: Annotated[str, Field(min_length=1, max_length=TESTER_COMPACT_SOURCE_MAX_CHARS)]

    @field_validator("source")
    @classmethod
    def _not_blank(cls, source: str) -> str:
        if not source.strip():
            raise ValueError("source must be the test file's code, not blank")
        return source


class TesterCompactOutput(Contract):
    """The compact Tester's single structured finish (§23.26): no tools, the
    factory validates and materializes ``files`` itself."""
    files: Annotated[list[TesterCompactFile], Field(max_length=TESTER_COMPACT_MAX_FILES)] = []
    ui_checks: list[UiCheck] = []
    notes: str = ""

    @field_validator("files", mode="before")
    @classmethod
    def _decode_files(cls, value: Any) -> Any:
        return decode_json_field(value, expected=list, max_chars=TESTER_COMPACT_FILES_JSON_MAX_CHARS,
                                 field="files")

    @field_validator("files")
    @classmethod
    def _unique_targets(cls, files: list[TesterCompactFile]) -> list[TesterCompactFile]:
        _require_unique((f.target_path for f in files), "target_path")
        return files

    def as_tester_output(self) -> TesterOutput:
        return TesterOutput(files=[TesterFile(target_path=f.target_path, covers=f.covers) for f in self.files],
                            ui_checks=self.ui_checks, notes=self.notes)


class TesterSingleOutput(Contract):
    """Flat native finish for one acceptance criterion on compatible profiles."""
    target_path: RelPath
    criterion_id: AcId
    source: Annotated[str, Field(min_length=1, max_length=TESTER_COMPACT_SOURCE_MAX_CHARS)]

    @field_validator("source")
    @classmethod
    def _not_blank(cls, source: str) -> str:
        if not source.strip():
            raise ValueError("source must be the test file's code, not blank")
        return source

    def as_compact(self) -> TesterCompactOutput:
        return TesterCompactOutput(files=[TesterCompactFile(
            target_path=self.target_path, covers=[self.criterion_id], source=self.source,
        )])

PlannerOutput = Plan


class TesterRecheckOutput(Contract):
    """The Tester's answer to a disputed hidden test (§11.7 step 8, §23.28): keep it,
    or rewrite it; a rewrite carries the complete new file in ``source``."""

    decision: Literal["keep", "rewritten"]
    reason: NonEmpty
    source: Annotated[str, Field(max_length=TESTER_COMPACT_SOURCE_MAX_CHARS)] | None = None

    @model_validator(mode="after")
    def _rewrite_has_source(self) -> "TesterRecheckOutput":
        if self.decision == "rewritten" and not (self.source or "").strip():
            raise ValueError("decision 'rewritten' needs source: the complete corrected test file")
        return self


class TriageDecision(Contract):
    """The developer's decision on one QA bug (§11.9)."""

    bug: Annotated[str, Field(pattern=r"^BUG-\d+$")]
    decision: Literal["accept", "not_a_bug", "needs_ba"]
    reason: str = ""
    task: str | None = None  # the fix task id, for "accept"


class FixerOutput(Contract):
    tasks: list[Task] = []
    suspect_hidden_tests: list[str] = []
    triage: list[TriageDecision] = []
    notes: str = ""


class BAOutput(Contract):
    """The BA's ruling on a disputed bug, from the ticket only (§11.9)."""

    decision: Literal["bug", "not_a_bug"]
    reason: NonEmpty
    ticket_quote: str = ""


class QAReviewOutput(Contract):
    """QA's answer to the developer's "not a bug" (§11.9)."""

    agree: bool
    reason: NonEmpty


BugStatus = Literal["open", "accepted", "fixed", "reopened", "retest_passed", "not_a_bug", "wont_fix"]
BUG_CLOSED: tuple[str, ...] = ("retest_passed", "not_a_bug", "wont_fix")


class BugEvent(Contract):
    ts: datetime
    who: Literal["qa", "developer", "ba", "factory"]
    action: str
    note: str = ""


class Bug(Contract):
    """One QA finding and its whole history (bugs.json, §11.9)."""

    id: Annotated[str, Field(pattern=r"^BUG-\d+$")]
    criterion: AcId
    title: str
    expected: str
    actual: str
    evidence: list[QAEvidence] = []
    status: BugStatus = "open"
    found_in: Annotated[int, Field(ge=1)] = 1
    reopens: Annotated[int, Field(ge=0)] = 0
    task: str | None = None
    ba_ruled: bool = False  # the BA ruled it a bug: the developer may not call it "not a bug" again
    qa_reviewed: bool = False  # QA already answered a "not a bug" for it
    history: list[BugEvent] = []


class BugBook(Contract):
    bugs: list[Bug] = []


ROLE_OUTPUT_MODELS: dict[str, type[Contract]] = {
    "mapper": MapperOutput,
    "analyst": AnalystOutput,
    "tester": TesterOutput,
    "tester_recheck": TesterRecheckOutput,
    "tester_compact": TesterCompactOutput,
    "planner": PlannerOutput,
    "builder": BuilderOutput,
    "reviewer": ReviewOutput,
    "fixer": FixerOutput,
    "qa": QAOutput,
    "ba": BAOutput,
    "qa_review": QAReviewOutput,
}


# --- §6.14 report.json (run report) ---------------------------------------


class StationTiming(Contract):
    """One station (phase) of the run. ``duration_s`` excludes time spent stopped."""

    station: str
    start: datetime
    end: datetime | None = None  # None while the station is still running
    duration_s: Annotated[float, Field(ge=0)] = 0.0
    model_calls: Count = 0
    tokens_in: Count = 0
    tokens_out: Count = 0
    cost_usd: Annotated[float, Field(ge=0)] = 0.0


class RoleUsage(Contract):
    role: str
    model_calls: Count = 0
    tokens_in: Count = 0
    tokens_out: Count = 0
    cost_usd: Annotated[float, Field(ge=0)] = 0.0
    retries: Count = 0
    fallbacks: Count = 0
    tool_calls: Count = 0
    tool_denials: Count = 0


class TaskLoops(Contract):
    id: str
    title: str
    status: str
    builder_runs: Count = 0
    review_rounds: Count = 0


class LoopCounts(Contract):
    tasks: list[TaskLoops] = []
    final_gate_cycles: Count = 0
    ci_fix_cycles: Count = 0
    retries: Count = 0
    fallbacks: Count = 0
    tool_denials: Count = 0
    questions: Count = 0


class ReportTotals(Contract):
    tokens_in: Count = 0
    tokens_out: Count = 0
    cost_usd: Annotated[float, Field(ge=0)] = 0.0
    model_calls: Count = 0
    wall_s: Annotated[float, Field(ge=0)] = 0.0
    active_s: Annotated[float, Field(ge=0)] = 0.0
    commits: Count = 0
    tests_baseline: Count = 0
    tests_passing: Count = 0
    tests_total: Count = 0
    hidden_passing: Count = 0
    hidden_total: Count = 0


class SlowStation(Contract):
    station: str
    duration_s: Annotated[float, Field(ge=0)]


class HeavyRole(Contract):
    role: str
    tokens: Count


class WhereItWent(Contract):
    """The tuning summary at the top of the report: 3 slowest stations, 3 most
    token-heavy roles, tasks with more than 2 builder runs."""

    slowest_stations: list[SlowStation] = []
    heaviest_roles: list[HeavyRole] = []
    long_tasks: list[TaskLoops] = []


class RunReport(Contract):
    run_id: str
    team: str
    phase: str
    started_at: datetime
    ended_at: datetime | None = None  # None while the run is still going
    generated_at: datetime
    where: WhereItWent = Field(default_factory=WhereItWent)
    stations: list[StationTiming] = []
    roles: list[RoleUsage] = []
    loops: LoopCounts = Field(default_factory=LoopCounts)
    totals: ReportTotals = Field(default_factory=ReportTotals)


class CompareRow(Contract):
    """One run in the side-by-side comparison."""

    run_id: str
    phase: str
    started_at: datetime
    tasks_merged: Count = 0
    tasks_total: Count = 0
    builder_runs: Count = 0
    review_rounds: Count = 0
    final_gate_cycles: Count = 0
    retries: Count = 0
    fallbacks: Count = 0
    tool_denials: Count = 0
    model_calls: Count = 0
    tokens_in: Count = 0
    tokens_out: Count = 0
    cost_usd: Annotated[float, Field(ge=0)] = 0.0
    wall_s: Annotated[float, Field(ge=0)] = 0.0
    commits: Count = 0
    tests_passing: Count = 0
    tests_total: Count = 0

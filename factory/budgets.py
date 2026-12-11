"""Budgets (SPEC §10.6).

Tracks the run-level ceilings: tokens and wall-clock minutes. The per-task and
per-cycle counters (builder runs, review rounds, final-gate cycles, CI-fix
cycles, agent steps) are enforced by the orchestrator against ``factory.yaml``
``limits``; this module owns the two ceilings that need running totals and an
80%/100% policy:

- at 80% of run tokens or minutes: ``budget_warning`` event, and the orchestrator
  tells the planner/fixer to prefer the smallest fix (``stuck_on``).
- at 100%: stop starting new jobs, run the final gate once on what exists (allowed
  to overrun by its own duration), ship, and write the summary.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

WARN_FRACTION = 0.8


@dataclass
class Budget:
    """Running totals for one run. ``clock`` is injectable for tests."""

    max_tokens: int
    max_minutes: int
    tokens_in: int = 0
    tokens_out: int = 0
    _started: float = 0.0
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        self._started = self.clock()

    def start(self, elapsed_seconds: float = 0.0) -> None:
        """(Re)start the minutes clock, optionally pre-loading elapsed time (resume)."""
        self._started = self.clock() - elapsed_seconds

    def add_tokens(self, tokens_in: int, tokens_out: int) -> None:
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def minutes(self) -> float:
        return (self.clock() - self._started) / 60.0

    @property
    def token_fraction(self) -> float:
        return self.tokens / self.max_tokens if self.max_tokens else 0.0

    @property
    def minute_fraction(self) -> float:
        return self.minutes / self.max_minutes if self.max_minutes else 0.0

    def warning(self) -> str | None:
        """A reason string when tokens or minutes are at/above 80%, else None."""
        if self.token_fraction >= WARN_FRACTION:
            return f"tokens at {self.token_fraction:.0%} of budget"
        if self.minute_fraction >= WARN_FRACTION:
            return f"minutes at {self.minute_fraction:.0%} of budget"
        return None

    def exhausted(self) -> bool:
        """True once tokens or minutes reach 100%: no new jobs start."""
        return self.token_fraction >= 1.0 or self.minute_fraction >= 1.0

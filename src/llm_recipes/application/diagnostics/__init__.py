"""Read-only checks. Providers return display-safe evidence or raise Problem."""

import time
from collections.abc import Callable
from dataclasses import dataclass

from llm_recipes.application.contracts import Finding
from llm_recipes.domain.contracts import Problem, Reason


@dataclass(frozen=True, slots=True)
class Evidence:
    value: str
    observed_at: float
    fresh: bool = True


@dataclass(frozen=True, slots=True)
class Check:
    subject: str
    read: Callable[[], str | Evidence] | None
    expected: str = ""
    optional: bool = False


@dataclass(frozen=True, slots=True)
class Doctor:
    checks: Callable[[str, str], tuple[Check, ...]]
    clock: Callable[[], float] = time.time

    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]:
        return tuple(self._inspect(check) for check in self.checks(scope, target))

    def _inspect(self, check: Check) -> Finding:
        if check.read is None:
            return Finding(check.subject, "info", "Skipped", self.clock(), fresh=False)
        try:
            observation = check.read()
        except Problem as error:
            optional = check.optional and error.reason == Reason.MISSING
            return Finding(
                check.subject,
                "info" if optional else "error",
                error.detail,
                self.clock(),
                error.reason,
                check.expected,
                remedy=error.remedy or "Retry inspection",
                fresh=error.reason == Reason.MISSING,
            )
        if isinstance(observation, str):
            observation = Evidence(observation, self.clock())
        reason: Reason | None = None
        detail, severity, remedy = "Available", "info", ""
        if not observation.fresh:
            reason = Reason.UNAVAILABLE
            detail, severity, remedy = "Stale evidence", "warning", "Retry inspection"
        elif check.expected and observation.value != check.expected:
            reason = Reason.CHANGED
            detail, severity, remedy = "Identity changed", "error", "Review changes"
        return Finding(
            check.subject,
            severity,
            detail,
            observation.observed_at,
            reason,
            check.expected,
            observation.value,
            remedy,
            observation.fresh,
        )

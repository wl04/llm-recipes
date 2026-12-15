"""Compare registered primary variants without selecting a model or applying a preset."""

from collections import defaultdict, deque
from dataclasses import replace

from llm_recipes.application.catalog import Resource
from llm_recipes.application.contracts import GPU, Row
from llm_recipes.application.preparation.assessment import Assessment
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.recommendations import Candidate, Target

from . import Draft
from .workspace import Evidence, ProfileWorkspace, Projection

_EVIDENCE_ERRORS = {
    Reason.MISSING,
    Reason.DENIED,
    Reason.UNAVAILABLE,
    Reason.INVALID,
    Reason.UNSUPPORTED,
    Reason.BLOCKED,
}


def _unverified(row: Row, error: Problem) -> Row:
    outcome = "unsupported" if error.reason == Reason.UNSUPPORTED else "compatibility unknown"
    return replace(row, state=f"Unranked / {outcome}", summary=f"{error.detail} / {row.summary}")


def _describe(row: Row, candidate: Candidate, position: str, reason: str) -> Row:
    outcome = candidate.compatibility.outcome.replace("_", " ")
    peak = candidate.estimate.peak_disk
    staging = "unknown" if peak is None else f"{peak:,} B"
    return replace(
        row,
        state=f"{position} / {outcome}",
        summary=f"{reason} / peak staging {staging} / {row.summary}",
    )


def _check_selection(
    workspace: ProfileWorkspace, draft: Draft, projection: Projection, first: Evidence | None
) -> None:
    evidence = projection.inputs
    if (
        evidence.store != workspace.materials.models.store
        or evidence.model != draft.model
        or evidence.release != draft.release
        or evidence.inputs.devices != workspace.profiles.devices()
        or projection.plan.assessment.selection != evidence.inputs.selection(()).target
    ):
        raise Problem(Reason.CHANGED, "Assessment does not match the selected inputs")
    if first and (
        evidence.inputs.bundle != first.inputs.bundle
        or evidence.roles != first.roles
        or evidence.assets != first.assets
    ):
        raise Problem(Reason.CHANGED, "Runtime or selected assets changed during comparison")


def _rank(workspace: ProfileWorkspace, draft: Draft, choices: tuple[Row, ...]) -> tuple[Row, ...]:
    assessments: list[Assessment] = []
    registrations: defaultdict[Target, deque[Row]] = defaultdict(deque)
    unranked: dict[str, Row] = {}
    first = None
    for row in choices:
        selected = replace(draft, model=row.key)
        try:
            projection = workspace.inspect(selected)
        except Problem as error:
            if error.reason not in _EVIDENCE_ERRORS and not (
                error.reason == Reason.CHANGED and error.resource == row.key
            ):
                raise
            unranked[row.key] = _unverified(row, error)
            continue
        _check_selection(workspace, selected, projection, first)
        first = first or projection.inputs
        assessment = projection.plan.assessment
        assessments.append(assessment)
        registrations[assessment.selection].append(row)

    ranked: list[Row] = []
    if assessments:
        ranking = assessments[0].rank(*assessments[1:])
        # Equal targets can have distinct registrations. Domain sorting is stable for ties.
        for index, candidate in enumerate(ranking.eligible, 1):
            row = registrations[candidate.target].popleft()
            ranked.append(_describe(row, candidate, f"Rank {index}", "Fits"))
        for exclusion in ranking.excluded:
            candidate = exclusion.candidate
            row = registrations[candidate.target].popleft()
            unranked[row.key] = _describe(row, candidate, "Unranked", exclusion.reasons[0])
    return (*ranked, *(unranked[row.key] for row in choices if row.key in unranked))


def _shared_inputs(
    workspace: ProfileWorkspace, draft: Draft
) -> tuple[tuple[GPU, ...], int, tuple[Resource, ...]]:
    devices = tuple(gpu for gpu in workspace.profiles.devices() if gpu.claim == draft.device)
    catalog = workspace.profiles.catalog
    records = tuple(catalog.get(key) for role, key in draft.references if role != "model")
    return devices, workspace.memory(), records


def compare(
    workspace: ProfileWorkspace,
    draft: Draft,
    choices: tuple[Row, ...],
    *,
    expected_hardware: GPU | None = None,
) -> tuple[Row, ...]:
    """Verify all registered models against one explicit draft and hardware snapshot."""
    current = workspace.choices("model")
    if len(current) != len(choices) or set(current) != set(choices):
        raise Problem(Reason.CHANGED, "Registered model choices changed; refresh before comparing")
    if not choices:
        return ()
    try:
        shared = _shared_inputs(workspace, draft)
    except Problem as error:
        if error.reason not in _EVIDENCE_ERRORS:
            raise
        rows = tuple(_unverified(row, error) for row in choices)
    else:
        devices, memory, _ = shared
        if expected_hardware is not None and devices != (expected_hardware,):
            raise Problem(Reason.CHANGED, "Selected device was replaced", draft.device)
        pinned = replace(
            workspace,
            profiles=replace(workspace.profiles, devices=lambda: devices),
            memory=lambda: memory,
        )
        rows = _rank(pinned, draft, choices)
        if _shared_inputs(workspace, draft) != shared:
            raise Problem(Reason.CHANGED, "Comparison inputs changed; refresh before comparing")
    if workspace.choices("model") != current:
        raise Problem(Reason.CHANGED, "Registered models changed during comparison")
    return rows

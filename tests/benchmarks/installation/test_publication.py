import os
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result
from tests.benchmarks.installation.test_tool import Case
from tests.benchmarks.installation.test_tool import case as case


@pytest.mark.parametrize("completed", range(6))
def test_perform_stops_before_next_effect_when_cancelled_between_commands(
    case: Case, completed: int
) -> None:
    tool = replace(case.tool, cancelled=lambda: len(case.run.calls) >= completed)
    (step,) = tool.plan(case.request).steps

    with pytest.raises(Problem) as error:
        tool.perform(step, "operation", recover=False)
    with pytest.raises(Problem) as recovery:
        tool.perform(step, "operation", recover=True)

    assert error.value.reason == recovery.value.reason == Reason.FAILED
    assert len(case.run.calls) == completed
    assert not (case.data / "betterbench").exists()
    assert not list(case.data.rglob("receipt.json"))
    if completed < 2:
        assert not list(case.data.iterdir())


def test_perform_keeps_receipt_private_when_cancelled_at_commit(case: Case) -> None:
    def cancelled() -> bool:
        return any(case.data.glob("*.stage/receipt.json"))

    tool = replace(case.tool, cancelled=cancelled)
    (step,) = tool.plan(case.request).steps

    with pytest.raises(Problem) as error:
        tool.perform(step, "operation", recover=False)
    with pytest.raises(Problem) as recovery:
        tool.perform(step, "operation", recover=True)

    assert error.value.reason == recovery.value.reason == Reason.FAILED
    assert cancelled()
    assert not (case.data / "betterbench").exists()


def test_perform_confirms_same_receipt_when_cancellation_arrives_after_commit(case: Case) -> None:
    destination = case.data / "betterbench"
    tool = replace(case.tool, cancelled=destination.exists)
    (step,) = tool.plan(case.request).steps

    result = tool.perform(step, "operation", recover=False)

    assert destination.is_dir()
    assert tool.perform(step, "operation", recover=True) == result
    assert dict(result)["installation"] == tool.inspect()[1]


def test_perform_preserves_empty_directory_when_destination_appears_at_commit(case: Case) -> None:
    destination = case.data / "betterbench"

    def compete() -> bool:
        if any(case.data.glob("*.stage/receipt.json")) and not destination.exists():
            destination.mkdir(mode=0o700)
        return False

    tool = replace(case.tool, cancelled=compete)
    (step,) = tool.plan(case.request).steps

    with pytest.raises(Problem) as error:
        tool.perform(step, "operation", recover=False)
    with pytest.raises(Problem) as recovery:
        tool.perform(step, "operation", recover=True)

    assert error.value.reason == recovery.value.reason == Reason.UNCERTAIN
    assert not list(destination.iterdir())
    assert any(case.data.glob("*.stage/receipt.json"))


class Interrupted(BaseException):
    pass


def test_perform_never_reuses_or_removes_partial_when_worker_interrupted(case: Case) -> None:
    def interrupt(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        result = case.run(argv, foreground=foreground)
        if "venv" in argv:
            raise Interrupted
        return result

    tool = replace(case.tool, run=interrupt)
    (step,) = tool.plan(case.request).steps
    with pytest.raises(Interrupted):
        tool.perform(step, "operation", recover=False)
    (stage,) = case.data.glob("*.stage")
    unknown = stage / "unknown"
    unknown.write_bytes(b"keep")
    calls = case.run.calls.copy()

    with pytest.raises(Problem) as recovery:
        tool.perform(step, "operation", recover=True)
    with pytest.raises(Problem):
        case.tool.perform(step, "operation", recover=False)

    assert recovery.value.reason == Reason.FAILED
    assert case.run.calls == calls
    assert not (case.data / "betterbench").exists()
    (retry,) = case.tool.plan(case.request).steps
    assert case.tool.perform(retry, "fresh", recover=False)
    assert unknown.read_bytes() == b"keep"


@pytest.mark.parametrize("change", ["store", "step", "data", "stage", "marker", "missing-marker"])
def test_perform_keeps_recovery_uncertain_when_stage_authority_changes(
    case: Case, change: str
) -> None:
    (step,) = case.tool.plan(case.request).steps
    case.run.version = "invalid"
    with pytest.raises(Problem):
        case.tool.perform(step, "operation", recover=False)
    (stage,) = case.data.glob("*.stage")
    (marker,) = case.data.glob("*.intent")
    calls = case.run.calls.copy()
    tool = case.tool
    if change == "store":
        tool = replace(tool, store="other")
    elif change == "step":
        step = replace(step, target=str(case.data))
    elif change == "data":
        case.data.rename(case.data.with_name("old"))
        case.data.mkdir(mode=0o700)
    elif change == "stage":
        stage.rename(case.data / "other")
        stage.mkdir(mode=0o700)
    elif change == "marker":
        marker.write_bytes(b"unknown")
    else:
        marker.unlink()

    with pytest.raises(Problem) as recovery:
        tool.perform(step, "operation", recover=True)

    assert recovery.value.reason == Reason.UNCERTAIN
    assert case.run.calls == calls


def test_perform_retains_uncertainty_when_publication_disappears(case: Case) -> None:
    (step,) = case.tool.plan(case.request).steps
    case.tool.perform(step, "operation", recover=False)
    (case.data / "betterbench").rename(case.data / "other")

    with pytest.raises(Problem) as recovery:
        case.tool.perform(step, "operation", recover=True)

    assert recovery.value.reason == Reason.UNCERTAIN


def test_perform_recovers_receipt_when_worker_interrupted_after_rename(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync = os.fsync
    destination = case.data / "betterbench"

    def interrupt(fd: int) -> None:
        sync(fd)
        if destination.exists() and os.path.samestat(os.fstat(fd), case.data.stat()):
            raise Interrupted

    monkeypatch.setattr(os, "fsync", interrupt)
    (step,) = case.tool.plan(case.request).steps
    with pytest.raises(Interrupted):
        case.tool.perform(step, "operation", recover=False)
    calls = case.run.calls.copy()

    result = case.tool.perform(step, "operation", recover=True)

    assert dict(result)["installation"] == case.tool.inspect()[1]
    assert case.run.calls == calls


def test_perform_retains_uncertainty_when_live_stage_and_marker_disappear(case: Case) -> None:
    def move(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        result = case.run(argv, foreground=foreground)
        if "venv" in argv:
            (stage,) = case.data.glob("*.stage")
            (marker,) = case.data.glob("*.intent")
            stage.rename(case.data / "moved")
            marker.rename(case.data / "other")
        return result

    tool = replace(case.tool, run=move)
    (step,) = tool.plan(case.request).steps

    with pytest.raises(Problem) as error:
        tool.perform(step, "operation", recover=False)

    assert error.value.reason == Reason.UNCERTAIN
    assert not (case.data / "betterbench").exists()
    assert not any("install" in argv for argv in case.run.calls)
    with pytest.raises(Problem) as recovery:
        replace(tool, run=case.run).perform(step, "operation", recover=True)
    assert recovery.value.reason == Reason.UNCERTAIN


def test_perform_leaves_foreign_scratch_intact_when_runner_swaps_directory(case: Case) -> None:
    def swap(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        result = case.run(argv, foreground=foreground)
        if "venv" in argv:
            scratch = Path(argv[-1]).parent
            scratch.rename(scratch.with_name("old"))
            scratch.mkdir(mode=0o700)
            (scratch / "unknown").write_bytes(b"keep")
        return result

    tool = replace(case.tool, run=swap)
    (step,) = tool.plan(case.request).steps

    with pytest.raises(Problem):
        tool.perform(step, "operation", recover=False)

    (unknown,) = case.data.rglob("unknown")
    assert unknown.read_bytes() == b"keep"
    assert not (case.data / "betterbench").exists()
    assert not any("install" in argv for argv in case.run.calls)

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import OptionList

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import Workspace
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.benchmark.selection import Selection, candidates, guard_install
from tests.benchmarks.installation.test_tool import Case
from tests.benchmarks.installation.test_tool import case as case
from tests.benchmarks.test_workflow import Child, Latency, install, workload
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, start
from tests.instances.test_runtime import preview
from tests.tui.benchmark.test_benchmark import benchmark, settle
from tests.tui.shell.test_shell import check_bar, rendered


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_benchmark_preserves_explicit_profile_match_across_resize_and_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    backend, profile = prepared(tmp_path, External())
    instance = start(backend, profile)
    install(monkeypatch, Child())

    async def run() -> None:
        async with benchmark(backend, Workspace.PROFILES, size) as (app, pilot):
            await pilot.press("tab", "tab", "enter", "home", "down", "enter")
            assert instance.key[:12] in rendered(app)
            await pilot.press("?", "ctrl+s")
            assert app.screen.id == "help"
            await pilot.press("escape")
            await settle(app, pilot)
            await pilot.resize_terminal(100, 26)
            await pilot.resize_terminal(*size)
            check_bar(app)
            assert instance.key[:12] in rendered(app)
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.target == profile.id
            assert dict(review.facts)["instance"] == instance.key
            assert dict(review.facts)["scope"] == "borrowed"
            assert app.focused is app.screen.query_one("#review-back")

    asyncio.run(run())


@pytest.mark.parametrize("when", ["preview", "approval"])
def test_benchmark_refuses_changed_profile_revision_before_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    backend, profile = prepared(tmp_path, External())
    install(monkeypatch, Child())

    async def run() -> None:
        async with benchmark(backend, Workspace.PROFILES, (80, 24)) as (app, pilot):
            await pilot.press("tab", "tab", "enter", "end", "enter")
            if when == "approval":
                await pilot.press("ctrl+s")
                await settle(app, pilot)
                assert "Run benchmark" in rendered(app)
            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Different"))
            if when == "approval":
                assert await pilot.click("#review-benchmark")
            else:
                await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert "Benchmark selection changed" in rendered(app)
            assert "Run benchmark" not in rendered(app)
            assert "View job" not in rendered(app)

    asyncio.run(run())


def test_benchmark_excludes_running_instance_of_older_saved_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = prepared(tmp_path, External())
    start(backend, profile)
    backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Different"))
    install(monkeypatch, Child())

    async def run() -> None:
        async with benchmark(backend, Workspace.PROFILES, (80, 24)) as (app, pilot):
            await pilot.press("tab", "tab", "enter")
            assert isinstance(app.focused, OptionList)
            assert "Borrow" not in rendered(app)
            assert "Temporary GPU service" in rendered(app)
            await pilot.press("escape", "ctrl+s")
            assert app.screen.id == "benchmark"

    asyncio.run(run())


@pytest.mark.integration
def test_candidates_require_idle_ready_matching_instances_with_integer_profile_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = prepared(tmp_path, External())
    start(backend, profile)
    profiles = backend.observe(Workspace.PROFILES)
    instances = backend.observe(Workspace.INSTANCES)
    (row,) = instances.rows
    details = dict(row.details)
    mismatches = (
        replace(row, actions=("connect",)),
        replace(row, actions=("stop",)),
        replace(row, details=tuple((details | {"profile": "other"}).items())),
        replace(row, details=tuple((details | {"profile_revision": True}).items())),
        replace(row, details=tuple((details | {"profile_revision": "1"}).items())),
    )
    service = Performance(profiles.store, (), backend, backend.benchmarks().reports)
    observed = instances
    monkeypatch.setattr(type(backend), "observe", lambda *_: observed)

    for mismatch in mismatches:
        observed = replace(instances, rows=(mismatch,))
        assert not candidates(service, profiles, profiles.rows[0])
        with pytest.raises(Problem, match="ready, idle"):
            candidates(service, instances, row)
    with pytest.raises(Problem, match="Selection unavailable"):
        candidates(replace(service, store="other"), profiles, profiles.rows[0])


@pytest.mark.integration
def test_guard_refuses_changed_workload_or_running_binding_in_replacement_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = prepared(tmp_path, External())
    instance = start(backend, profile)
    install(monkeypatch, Child())
    snapshot = backend.observe(Workspace.INSTANCES)
    (row,) = snapshot.rows
    provider = Latency().describe()
    selection = Selection(snapshot, row, provider, provider.presets[0], row)
    review = preview(backend, workload(instance.key))
    (step,) = review.steps
    selection.guard(review)

    for key in ("revision", "service", "port", "profile", "profile_revision", "image"):
        inputs = tuple((dict(step.inputs) | {key: "changed"}).items())
        with pytest.raises(Problem, match="selection changed"):
            selection.guard(replace(review, steps=(replace(step, inputs=inputs),)))
    for key in ("provider", "version", "preset", "instance", "scope", "model", "request"):
        facts = tuple((dict(review.facts) | {key: "changed"}).items())
        inputs = tuple((dict(step.inputs) | dict(facts)).items())
        with pytest.raises(Problem, match="selection changed"):
            selection.guard(replace(review, facts=facts, steps=(replace(step, inputs=inputs),)))


@pytest.mark.integration
def test_guard_install_refuses_change_of_provider_version_or_directory(
    tmp_path: Path, case: Case
) -> None:
    backend, _ = prepared(tmp_path, External())
    review = preview(replace(backend, tool_runner=case.run), case.request)
    provider = backend.benchmarks().providers[0].describe()
    guard_install(review.store, case.request, provider, review)

    for other in (replace(provider, version="changed"), replace(provider, name="other")):
        with pytest.raises(Problem, match="selection changed"):
            guard_install(review.store, case.request, other, review)
    with pytest.raises(Problem, match="selection changed"):
        guard_install(review.store, case.request, provider, replace(review, target="other"))

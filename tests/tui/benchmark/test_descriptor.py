from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.workspaces.benchmark.selection import Selection
from tests.benchmarks.test_workflow import Child, Latency, install, workload
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared
from tests.instances.test_runtime import preview


def test_guard_rejects_same_named_preset_with_different_phases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = prepared(tmp_path, External())
    install(monkeypatch, Child())
    snapshot = backend.observe(Workspace.PROFILES)
    descriptor = Latency().describe()
    preset = replace(descriptor.presets[0], phases=("ping", "concurrency"))
    displayed = replace(descriptor, presets=(preset,))
    selection = Selection(snapshot, snapshot.rows[0], displayed, preset, None)
    review = preview(backend, workload(profile.id, temporary=True))

    with pytest.raises(Problem, match="selection changed"):
        selection.guard(review)

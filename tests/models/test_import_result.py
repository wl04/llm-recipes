from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState
from llm_recipes.application.models.workspace import completed_import
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Options, Problem, Reason
from tests.models.fixtures import gguf
from tests.models.import_fixture import queue_import


@pytest.mark.parametrize(
    ("outputs", "reason"),
    [
        ((), Reason.MISSING),
        ((("model", True), ("proof", "invalid")), Reason.MISSING),
        ((("model", "malformed"), ("proof", "invalid")), Reason.CHANGED),
    ],
    ids=["missing-output", "mistyped-model-id", "malformed-model"],
)
def test_completed_import_refuses_handoff_when_registration_evidence_is_invalid(
    tmp_path: Path, outputs: Options, reason: Reason
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "tiny.gguf"
    source.write_bytes(gguf("tiny"))
    queue_import(backend, source, "import-result")
    (job,) = backend.jobs.recent()
    completed = backend.operations(job_id=job.id).run(job.id, job.revision)
    assert completed.state == JobState.SUCCEEDED
    models = backend.editor().materials.models
    models.catalog.publish((Resource("malformed", Kind.MODEL, "Malformed", "{}"),))
    progress = (*completed.progress[:-1], replace(completed.progress[-1], outputs=outputs))

    with pytest.raises(Problem) as caught:
        completed_import(models, replace(completed, progress=progress))

    assert caught.value.reason == reason

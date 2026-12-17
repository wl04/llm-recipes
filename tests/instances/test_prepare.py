from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.profiles import Draft, Profile
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.hardware import LinuxHost
from tests.adapters.strata.fixture import gguf
from tests.instances.external import DEVICE, External, Hardware, Process
from tests.instances.test_runtime import approve, install, preview
from tests.models.import_fixture import cached_manifest, queue_import


def selected(
    tmp_path: Path, run: External, filename: str = "model.gguf", *, pinned: bool = False
) -> tuple[Launcher, Profile]:
    app = launcher(None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run)
    store = app.store.initialize()
    source = tmp_path / filename
    source.write_bytes(gguf())
    if pinned:
        manifest = cached_manifest(app, tmp_path / "model.json", {filename: source.read_bytes()})
        key = approve(app, preview(app, Request("models.acquire", str(manifest))), "register")
    else:
        key = queue_import(app, source, "register").job_id
    assert app.run_worker(key, 1).state == JobState.SUCCEEDED
    (variant,) = app.materials(store).models.catalog.list(Kind.VARIANT)
    release = install(app, tmp_path / "source")
    draft = Draft("Local", variant.id, release, DEVICE.claim, 5190, "local-api")
    return app, app.profiles().create(draft)


@pytest.mark.parametrize("name", ["model+variant.gguf", "x" * 250 + ".gguf"])
def test_prepare_mounts_accepted_model_basenames_through_launch(tmp_path: Path, name: str) -> None:
    run = External()
    app, profile = selected(tmp_path, run, name)
    job = approve(app, preview(app, Request("prepare", profile.id)), "prepare")

    result = app.run_worker(job, 1)

    assert result.state == JobState.SUCCEEDED, result.progress
    assert "/model/" + name in next(iter(run.processes.values())).mounts
    assert not preview(app, Request("instances.start", profile.id)).blockers


def test_profile_rejects_misaligned_context_on_create_edit_and_import(tmp_path: Path) -> None:
    from llm_recipes.application.profiles.portable import export_profile, import_profile

    app, profile = selected(tmp_path, External(), pinned=True)
    profiles = app.profiles()
    invalid = replace(profile.draft, name="Misaligned", settings=(("context", 1025),))
    portable = export_profile(profiles, profile.id).replace(b'"context":8192', b'"context":1025')

    with pytest.raises(Problem) as error:
        profiles.create(invalid)
    assert error.value.reason == Reason.INVALID
    with pytest.raises(Problem) as error:
        profiles.edit(profile.id, 1, invalid)
    assert error.value.reason == Reason.INVALID
    assert profiles.get(profile.id) == profile
    assert "Incompatible runtime settings" in import_profile(profiles, portable).blockers


def test_memory_requires_one_positive_linux_total_when_assessing_host(tmp_path: Path) -> None:
    memory = tmp_path / "proc/meminfo"
    memory.parent.mkdir()
    memory.write_text("MemTotal:   2048 kB\nMemFree: 44 kB\n")

    assert LinuxHost(tmp_path).memory() == 2097152
    memory.write_text("MemFree: 44 kB\n")
    with pytest.raises(Problem):
        LinuxHost(tmp_path).memory()


def test_prepare_reuses_complete_verified_pack_and_image_across_profile_edits(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    request = Request("prepare", profile.id)
    plan = preview(app, request)
    assert not plan.blockers
    assert [s.kind for s in plan.steps] == ["pull-base", "build-image", "convert"]
    assert not run.effects

    prepared = app.run_worker(approve(app, plan, "prepare"), 1)

    assert prepared.state == JobState.SUCCEEDED, prepared.progress
    assert run.effects == ["pull", "build", "create", "start"]
    (writer,) = run.processes.values()
    assert set(writer.mounts) == {"/runtime", "/model/model.gguf", "/output"}
    assert writer.args[-2:] == ("pack", "bf16")
    assert writer.status == "exited"
    assert not preview(replace(app, offline=True), request).steps
    settings = (("context", 4096),)
    app.profiles().edit(profile.id, 1, replace(profile.draft, settings=settings))
    reused = preview(app, request)
    assert not reused.steps
    assert not reused.blockers
    assert dict(reused.facts)["peak_disk"] == 0
    assert dict(reused.facts)["transfer_bytes"] == 0
    app.profiles().edit(profile.id, 2, replace(profile.draft, settings=(("compat_bf16", False),)))
    assert [s.kind for s in preview(app, request).steps] == ["convert"]


@pytest.mark.parametrize("fault", ["extra", "hardlink", "symlink", "invalid", "exit"])
def test_prepare_rejects_unsafe_or_invalid_outputs_after_confirmed_exit(
    tmp_path: Path,
    fault: str,
) -> None:
    def alter(proc: Process) -> None:
        pack = proc.mounts["/output"] / "pack"
        if fault == "extra":
            (pack.parent / "unrelated.bin").write_bytes(b"bad")
        elif fault == "symlink":
            (pack / "oops").symlink_to(tmp_path / "model.gguf")
        elif fault == "hardlink":
            (pack / "oops").hardlink_to(tmp_path / "model.gguf")
        elif fault == "invalid":
            (pack / "index.txt").write_text("invalid")
        else:
            proc.exit_code = 2

    run = External(after=alter)
    app, profile = selected(tmp_path, run)
    request = Request("prepare", profile.id)
    key = approve(app, preview(app, request), "prepare")

    result = app.run_worker(key, 1)

    assert result.state == JobState.FAILED, result.progress
    assert result.progress[-1].state == "failed"
    assert (tmp_path / "model.gguf").read_bytes() == gguf()
    assert not app.materials(app.store.identity()).models.catalog.list(Kind.CONVERSION)


def test_prepare_recovers_completed_conversion_after_lost_exit_without_restarting(
    tmp_path: Path,
) -> None:
    run = External(lost="wait")
    app, profile = selected(tmp_path, run)
    request = Request("prepare", profile.id)
    key = approve(app, preview(app, request), "prepare")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    effects = list(run.effects)

    result = app.operations().reconcile(key, pending.revision)

    assert result.state == JobState.SUCCEEDED, result.progress
    assert not preview(app, request).steps
    assert run.effects == effects
    (proc,) = run.processes.values()
    output = proc.mounts["/output"] / "pack/dense.bin"
    output.chmod(0o600)
    output.write_bytes(b"efgh")
    output.chmod(0o400)
    with pytest.raises(Problem) as error:
        preview(app, request)
    assert error.value.reason == Reason.CHANGED

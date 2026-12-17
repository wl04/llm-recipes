import fcntl
import os
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU, Finding, JobState, Request
from llm_recipes.application.diagnostics import Doctor
from llm_recipes.application.models.importing import import_request
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.diagnostics import target_checks
from llm_recipes.infrastructure.processes import Result
from tests.adapters.tabbyapi.fixture import write_model
from tests.instances.external import DEVICE, IMAGE, External, Hardware
from tests.instances.test_clients import bound
from tests.instances.test_lifecycle import prepared, start
from tests.instances.test_prepare import selected
from tests.instances.test_projector import PIN, setup_projector
from tests.instances.test_providers import configured
from tests.instances.test_runtime import approve, preview


@pytest.fixture(autouse=True)
def runtime_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))


def diagnose(app: Launcher, scope: str, key: str) -> dict[str, Finding]:
    runtime = app.runtime(app.materials(app.store.identity()))
    clients = app.clients()
    doctor = Doctor(lambda scope, target: target_checks(runtime, clients, scope, target))
    return {item.subject: item for item in doctor.diagnose(scope, key)}


def test_diagnose_verifies_saved_inputs_without_writes_when_prepared(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    effects = run.effects.copy()
    files = {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")}

    findings = diagnose(app, "profile", profile.id)

    assert {
        "profile",
        "model",
        "gpu:selected",
        "bundle",
        "installation",
        "conversions",
        "port",
    } <= findings.keys()
    assert all(item.reason is None and item.fresh for item in findings.values())
    assert findings["installation"].observed == IMAGE
    assert findings["gpu:selected"].expected == findings["gpu:selected"].observed != ""
    assert run.effects == effects
    assert {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")} == files


def test_diagnose_preserves_independent_errors_when_gpu_denied(tmp_path: Path) -> None:
    class Denied(Hardware):
        def gpus(self) -> tuple[GPU, ...]:
            raise Problem(Reason.DENIED, "Device access denied")

        def check_port(self, port: int) -> str:
            assert port == 5190
            raise Problem(Reason.CONFLICT, "TCP listener detected")

    run = External()
    app, profile = selected(tmp_path, run)
    source = tmp_path / "model.gguf"
    content = source.read_bytes()
    source.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))

    findings = diagnose(replace(app, host=Denied(tmp_path)), "profile", profile.id)

    assert findings["gpu:selected"].reason == Reason.DENIED
    assert not findings["gpu:selected"].fresh
    assert findings["port"].reason == Reason.CONFLICT
    assert findings["model"].reason == Reason.CHANGED
    assert findings["installation"].reason == Reason.MISSING
    assert findings["bundle"].reason is None
    assert not run.effects


def test_diagnose_compares_full_gpu_identity_when_slot_reused(tmp_path: Path) -> None:
    class Replaced(Hardware):
        def gpus(self) -> tuple[GPU, ...]:
            return (replace(DEVICE, unique_id=43),)

    app, profile = selected(tmp_path, External())

    gpu = diagnose(replace(app, host=Replaced(tmp_path)), "profile", profile.id)["gpu:selected"]

    assert gpu.reason == Reason.CHANGED
    assert gpu.fresh
    assert gpu.expected
    assert gpu.observed
    assert gpu.expected != gpu.observed


@pytest.mark.parametrize("enabled", [True, False])
def test_diagnose_checks_only_enabled_pins_without_acquiring_missing_projector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    run = External()
    app, profile, transfer = setup_projector(tmp_path, monkeypatch, run, enabled=enabled)

    findings = diagnose(app, "profile", profile.id)

    if enabled:
        assert findings["asset:projector"].reason == Reason.MISSING
        assert findings["asset:projector"].expected == PIN.sha256
    else:
        assert "asset:projector" not in findings
    assert PIN.url not in str(findings)
    assert not transfer.offsets
    assert not run.effects
    assert not (app.store.roots.data / "blobs").exists()


def test_diagnose_reports_changed_conversion_when_output_modified(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    (writer,) = run.processes.values()
    output = writer.mounts["/output"] / "pack/dense.bin"
    output.chmod(0o600)
    output.write_bytes(b"efgh")
    output.chmod(0o400)

    findings = diagnose(app, "profile", profile.id)

    assert findings["conversions"].reason == Reason.CHANGED
    assert findings["installation"].observed == IMAGE


def test_diagnose_reports_missing_exact_image_when_installation_record_remains(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)

    def missing(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv[5:7] == ("image", "inspect") and argv[-1] == IMAGE:
            return Result(1, err="Error: No such image: missing")
        return run(argv)

    app = replace(app, docker=replace(app.docker, run=missing))

    findings = diagnose(app, "profile", profile.id)

    assert findings["installation"].reason == Reason.MISSING
    assert findings["installation"].expected == IMAGE


@pytest.mark.parametrize(
    ("subject", "mount", "child"),
    [
        ("model", "/model/model.gguf", ""),
        ("conversion:pack", "/model/pack", "dense.bin"),
        ("bundle", "/runtime", "Dockerfile"),
    ],
)
def test_diagnose_reports_instance_content_drift_when_mount_identity_is_unchanged(
    tmp_path: Path, subject: str, mount: str, child: str
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    app.profiles().edit(profile.id, 1, replace(profile.draft, served_id="new-id"))
    source = run.processes[instance.container].mounts[mount] / child
    before = source.stat()
    content = source.read_bytes()
    source.chmod(0o600)
    source.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
    source.chmod(before.st_mode)
    assert os.path.samestat(before, source.stat())
    effects = run.effects.copy()
    files = {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")}

    findings = diagnose(app, "instance", instance.key)

    assert findings[f"mount:{mount}"].reason is None
    assert findings[subject].reason == Reason.CHANGED
    assert findings[subject].expected
    for other in {"model", "conversion:pack", "bundle"} - {subject}:
        assert findings[other].reason is None
        assert findings[other].expected == findings[other].observed != ""
    assert findings["served_id"].expected == findings["served_id"].observed == "local-api"
    assert run.effects == effects
    assert {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")} == files


@pytest.mark.parametrize("enabled", [True, False])
def test_diagnose_checks_only_mounted_draft_when_profile_no_longer_references_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    run = External()
    app, profile, _ = configured(tmp_path, "tabbyapi", run, monkeypatch)
    source = write_model(tmp_path / "draft", split=True)
    job = approve(app, preview(app, import_request((source,), "symlink")), "draft")
    assert app.run_worker(job, 1).state == JobState.SUCCEEDED
    variants = app.materials(app.store.identity()).models.catalog.list(Kind.VARIANT)
    (draft,) = (variant for variant in variants if variant.id != profile.draft.model)
    selection = replace(
        profile.draft, assets=(("draft", draft.id),), settings=(("draft", enabled),)
    )
    app.profiles().edit(profile.id, 1, selection)
    job = approve(app, preview(app, Request("prepare", profile.id)), "prepare")
    assert app.run_worker(job, 1).state == JobState.SUCCEEDED
    instance = start(app, profile)
    app.profiles().edit(profile.id, 2, profile.draft)
    config = source / "config.json"
    config.write_bytes(config.read_bytes() + b" ")

    findings = diagnose(app, "instance", instance.key)

    if enabled:
        assert findings["mount:/draft/config.json"].reason is None
        assert findings["asset:draft"].reason == Reason.CHANGED
    else:
        assert "asset:draft" not in findings
    assert findings["model"].reason is None


def test_diagnose_uses_instance_snapshot_when_profile_edited_and_mount_missing(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    app.profiles().edit(profile.id, 1, replace(profile.draft, served_id="new-id"))
    (tmp_path / "model.gguf").unlink()
    effects = run.effects.copy()

    findings = diagnose(app, "instance", instance.key)

    assert findings["instance"].reason is None
    assert findings["mount:/model/model.gguf"].reason == Reason.MISSING
    assert findings["served_id"].expected == findings["served_id"].observed == "local-api"
    assert run.effects == effects


def test_diagnose_refuses_service_probe_when_container_replaced(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    run.processes[instance.container].id = "d" * 64

    def unexpected(*_args: object) -> bytes:
        raise AssertionError("Do not contact a different container")

    findings = diagnose(replace(app, verifier=Verifier(unexpected)), "instance", instance.key)

    assert findings["instance"].reason == Reason.CHANGED
    assert not findings["served_id"].observed


def test_diagnose_reports_service_mismatch_without_echoing_untrusted_id(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    wrong = Verifier(lambda *_: b'{"data":[{"id":"private-example"}]}')

    findings = diagnose(replace(app, verifier=wrong), "instance", instance.key)

    assert findings["served_id"].expected == "local-api"
    assert findings["served_id"].reason == Reason.CHANGED
    assert "private-example" not in str(findings)


def test_diagnose_reports_stale_managed_client_without_edits_or_pi_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile, path = bound(tmp_path)
    changed = path.read_text().replace("local-api", "other-api")
    path.write_text(changed)
    flock = fcntl.flock

    def shared_guard(fd: int, operation: int) -> None:
        assert os.path.samestat(os.fstat(fd), app.store.authority.stat())
        assert operation == fcntl.LOCK_SH | fcntl.LOCK_NB
        flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", shared_guard)

    findings = diagnose(app, "profile", profile.id)

    assert findings["client:pi"].reason == Reason.CHANGED
    assert "private-example" not in str(findings)
    assert path.read_text() == changed


def test_diagnose_reports_reserved_target_drift_when_profile_settings_change(
    tmp_path: Path,
) -> None:
    app, profile, path = bound(tmp_path)
    original = path.read_bytes()
    draft = replace(profile.draft, settings=(("context", 4096),))
    edited = app.profiles().edit(profile.id, profile.revision, draft)

    findings = diagnose(app, "profile", edited.id)

    assert findings["binding"].reason == Reason.CHANGED
    assert findings["binding"].expected != findings["binding"].observed
    assert findings["client:pi"].reason is None
    assert path.read_bytes() == original

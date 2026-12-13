import hashlib
import io
import json
import os
from collections.abc import Callable
from http.client import HTTPMessage
from pathlib import Path
from urllib.request import Request

import doctor
import pytest
import radiance_models as radiance
import readiness
import recipe_preparation
from launcher import Recipe
from local_artifacts import inventory_removal
from radiance_gpu import RadianceDevice
from readiness import HostChecks

PAYLOAD = b"tiny Radiance weights"
RECIPE = "radiance-qwen4-35b-a3b-iq4r-v4"
MODEL = "qwen4-35b-a3b-radiance-iq4r-v4"
REPOSITORY = "StillDeadcode/qwen4-35b-a3b-iqr-v4"
REVISION = "d9d4be884da6da7b7b80cdc77fd3de6c38202bee"
FILENAME = "qwen4-35b-a3b-iq4r-v4-df2.rad"
RELATIVE = f"models/{MODEL}/{FILENAME}"


def model_lock() -> dict[str, object]:
    return {
        "model_id": MODEL,
        "repository": REPOSITORY,
        "revision": REVISION,
        "files": [
            {
                "path": FILENAME,
                "size_bytes": len(PAYLOAD),
                "sha256": hashlib.sha256(PAYLOAD).hexdigest(),
            }
        ],
    }


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    recipe = tmp_path / RECIPE
    (recipe / "config").mkdir(parents=True)
    (recipe / "config/models.lock.json").write_text(json.dumps(model_lock()))
    return recipe, tmp_path / "data"


def prepare(roots: tuple[Path, Path], *, download: bool = False) -> None:
    recipe, models = roots
    radiance.prepare_model(
        recipe,
        models,
        lock_sha256=radiance.load_model(recipe).lock_sha256,
        approved_file=RELATIVE if download else None,
    )


def fail_on_download(*_args: object) -> None:
    pytest.fail("Unexpected network request")


def put_local_model(models: Path, content: bytes = PAYLOAD) -> Path:
    path = models / RELATIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repository", "another/repository"),
        ("model_id", "another-model"),
        ("revision", "main"),
        ("files", []),
        ("extra", 1),
    ],
)
def test_load_model_rejects_unpinned_or_extra_fields(
    roots: tuple[Path, Path], field: str, value: object
) -> None:
    recipe, _ = roots
    lock = model_lock()
    lock[field] = value
    (recipe / "config/models.lock.json").write_text(json.dumps(lock))

    with pytest.raises(ValueError, match=r"Invalid|Redirected|regular file"):
        radiance.load_model(recipe)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("path", "../target.rad"),
        ("path", "target.gguf"),
        ("path", "target%2frad.rad"),
        ("size_bytes", True),
        ("size_bytes", 0),
        ("sha256", "x" * 64),
    ],
)
def test_load_model_rejects_invalid_locked_file(
    roots: tuple[Path, Path], field: str, value: object
) -> None:
    recipe, _ = roots
    lock = model_lock()
    files = lock["files"]
    assert isinstance(files, list)
    files[0][field] = value
    (recipe / "config/models.lock.json").write_text(json.dumps(lock))

    with pytest.raises(ValueError, match=r"Invalid|Redirected|regular file"):
        radiance.load_model(recipe)


def test_load_model_rejects_duplicate_keys_in_lock(roots: tuple[Path, Path]) -> None:
    recipe, _ = roots
    path = recipe / "config/models.lock.json"
    path.write_text(path.read_text().replace('"revision":', '"revision": "main", "revision":'))

    with pytest.raises(ValueError, match="Duplicate"):
        radiance.load_model(recipe)


def test_load_model_resolves_absolute_native_path_without_host_data(
    roots: tuple[Path, Path],
) -> None:
    recipe, _ = roots

    assert radiance.load_model(recipe).path(Path("/models")) == Path("/models") / RELATIVE


def test_prepare_model_downloads_only_approved_pinned_file(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots
    requests: list[str] = []

    def open_download(url: str) -> io.BytesIO:
        requests.append(url)
        return io.BytesIO(PAYLOAD)

    monkeypatch.setattr(radiance, "_open_download", open_download)
    prepare(roots, download=True)

    assert requests == [f"https://huggingface.co/{REPOSITORY}/resolve/{REVISION}/{FILENAME}"]
    assert (models / RELATIVE).read_bytes() == PAYLOAD
    assert radiance.inspect_model(recipe, models) == models / RELATIVE


def test_prepare_model_refuses_unapproved_missing_bytes(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, models = roots
    monkeypatch.setattr(radiance, "_open_download", fail_on_download)

    with pytest.raises(ValueError, match="not approved"):
        prepare(roots)

    assert not (models / RELATIVE).exists()


def test_prepare_model_rejects_changed_approved_lock_before_work(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots
    approved = radiance.load_model(recipe).lock_sha256
    lock = recipe / "config/models.lock.json"
    lock.write_text(lock.read_text() + "\n")
    monkeypatch.setattr(radiance, "_open_download", fail_on_download)

    with pytest.raises(ValueError, match="approved lock"):
        radiance.prepare_model(recipe, models, lock_sha256=approved, approved_file=RELATIVE)

    assert not models.exists()


def test_prepare_model_rejects_lock_changed_during_download(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots

    def open_download(_url: str) -> io.BytesIO:
        lock = recipe / "config/models.lock.json"
        lock.write_text(lock.read_text() + "\n")
        return io.BytesIO(PAYLOAD)

    monkeypatch.setattr(radiance, "_open_download", open_download)
    with pytest.raises(ValueError, match="approved lock"):
        prepare(roots, download=True)

    assert not (models / RELATIVE).exists()
    assert not list((models / RELATIVE).parent.iterdir())


def test_prepare_model_does_not_replace_concurrent_payload(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots
    other_content = b"other writer"

    def open_download(_url: str) -> io.BytesIO:
        put_local_model(models, other_content)
        return io.BytesIO(PAYLOAD)

    monkeypatch.setattr(radiance, "_open_download", open_download)
    with pytest.raises(FileExistsError):
        prepare(roots, download=True)

    assert (models / RELATIVE).read_bytes() == other_content
    assert not radiance.receipt_path(recipe, models).exists()
    assert sorted(path.name for path in (models / RELATIVE).parent.iterdir()) == [FILENAME]


def test_prepare_model_reuses_verified_shared_bytes_without_network(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots
    model = put_local_model(models)
    original_inode = model.stat().st_ino
    monkeypatch.setattr(radiance, "_open_download", fail_on_download)

    with pytest.raises(FileNotFoundError, match="receipt"):
        radiance.inspect_model(recipe, models)
    prepare(roots)
    first_receipt = radiance.receipt_path(recipe, models).stat()
    prepare(roots)

    assert radiance.inspect_model(recipe, models) == model
    assert model.stat().st_ino == original_inode
    assert radiance.receipt_path(recipe, models).stat().st_ino == first_receipt.st_ino


def test_prepare_model_refreshes_stale_receipt_only_after_local_rehash(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots
    model = put_local_model(models)
    monkeypatch.setattr(radiance, "_open_download", fail_on_download)
    prepare(roots)
    receipt = radiance.receipt_path(recipe, models)
    first_receipt = receipt.read_bytes()
    model.write_bytes(PAYLOAD)

    with pytest.raises(FileNotFoundError, match="verification"):
        radiance.inspect_model(recipe, models)
    original_inode = model.stat().st_ino
    prepare(roots)

    assert receipt.read_bytes() != first_receipt
    assert radiance.inspect_model(recipe, models) == model
    assert model.stat().st_ino == original_inode


def test_prepare_model_preserves_wrong_same_size_bytes_and_receipt(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots
    model = put_local_model(models)
    monkeypatch.setattr(radiance, "_open_download", fail_on_download)
    prepare(roots)
    receipt = radiance.receipt_path(recipe, models)
    first_receipt = receipt.read_bytes()
    wrong_bytes = b"x" * len(PAYLOAD)
    model.write_bytes(wrong_bytes)

    with pytest.raises(ValueError, match="SHA-256"):
        prepare(roots, download=True)

    assert model.read_bytes() == wrong_bytes
    assert receipt.read_bytes() == first_receipt


@pytest.mark.parametrize("content", [b"short", b"wrong" * len(PAYLOAD), b"x" * len(PAYLOAD)])
def test_prepare_model_does_not_publish_invalid_download(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    recipe, models = roots
    monkeypatch.setattr(radiance, "_open_download", lambda _url: io.BytesIO(content))

    with pytest.raises(ValueError, match=r"size|SHA-256"):
        prepare(roots, download=True)

    assert not (models / RELATIVE).exists()
    assert not radiance.receipt_path(recipe, models).exists()
    assert not list((models / RELATIVE).parent.iterdir())


def test_prepare_model_preserves_prior_receipt_when_cancelled_during_download(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, models = roots
    model = put_local_model(models)
    prepare(roots)
    receipt = radiance.receipt_path(recipe, models)
    first_receipt = receipt.read_bytes()
    model.unlink()

    cancelled = False

    class InterruptedDownload(io.BytesIO):
        def read1(self, size: int | None = -1) -> bytes:
            nonlocal cancelled
            cancelled = True
            return super().read1(size)

    monkeypatch.setattr(radiance, "_open_download", lambda _url: InterruptedDownload(PAYLOAD))
    with pytest.raises(InterruptedError, match="Cancelled"):
        radiance.prepare_model(
            recipe,
            models,
            lock_sha256=radiance.load_model(recipe).lock_sha256,
            approved_file=RELATIVE,
            cancelled=lambda: cancelled,
        )

    assert receipt.read_bytes() == first_receipt
    assert not list(model.parent.iterdir())


@pytest.mark.parametrize("redirected", ["payload", "bundle", "receipt", "lock"])
def test_inspect_model_rejects_redirected_paths(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, redirected: str
) -> None:
    recipe, models = roots
    model = put_local_model(models)
    prepare(roots)
    monkeypatch.setattr(radiance, "_open_download", fail_on_download)
    path = {
        "payload": model,
        "bundle": model.parent,
        "receipt": radiance.receipt_path(recipe, models),
        "lock": recipe / "config/models.lock.json",
    }[redirected]
    alternative = path.with_name("alternative")
    path.rename(alternative)
    path.symlink_to(alternative)

    with pytest.raises(ValueError, match=r"Invalid|Redirected|regular file"):
        radiance.inspect_model(recipe, models)

    assert path.is_symlink()


def test_inspect_model_rejects_special_payload_without_blocking(roots: tuple[Path, Path]) -> None:
    recipe, models = roots
    path = models / RELATIVE
    path.parent.mkdir(parents=True)
    os.mkfifo(path)

    with pytest.raises(ValueError, match="regular file"):
        radiance.inspect_model(recipe, models)


@pytest.mark.parametrize(
    "redirect",
    [
        "http://cas-bridge.xethub.hf.co/path",
        "https://other.example/path",
        "https://huggingface.co/other/resolve/main/model.rad",
    ],
)
def test_download_rejects_redirect_outside_pinned_artifact_storage(redirect: str) -> None:
    request = Request(f"https://huggingface.co/{REPOSITORY}/resolve/{REVISION}/{FILENAME}")

    with pytest.raises(ValueError, match="redirect"):
        radiance._StorageRedirect().redirect_request(
            request, io.BytesIO(), 302, "", HTTPMessage(), redirect
        )


@pytest.fixture
def recipe(roots: tuple[Path, Path], tmp_path: Path) -> Recipe:
    recipe_directory, _ = roots
    (recipe_directory / "config/radiance.yaml").write_text(
        "server:\n"
        "  host: 0.0.0.0\n"
        "  port: 8090\n"
        "models:\n"
        f"  {MODEL}:\n"
        f"    model: /models/{RELATIVE}\n"
        "    tp: 1\n"
        "    max-num-seqs: 1\n"
        "    max-model-len: 266240\n"
        "    max-num-batched-tokens: 2048\n"
        "    kv-cache-dtype: i8\n"
        "    ngram-placement: disk\n"
        "    mm-max-patches: 0\n"
        "    checkpoint-slots: 0\n"
        "    num-speculative-tokens: 0\n"
    )
    runtime = tmp_path / "runtimes/radiance/releases/v2.9.0"
    (runtime / "container").mkdir(parents=True)
    (runtime / "runtime.json").write_text('{"image": "test/radiance:2.9.0"}')
    (runtime / "container/versions.lock.json").write_text('{"gpu_arch": "gfx1201"}')
    scripts = runtime.parents[1] / "scripts"
    scripts.mkdir()
    (scripts / "serve.sh").write_text("#!/bin/sh\n")
    return Recipe(
        RECIPE,
        recipe_directory,
        "radiance/v2.9.0",
        runtime,
        "radiance",
        "radiance",
        "test/radiance:2.9.0",
        8090,
        266240,
        "off",
        "off",
    )


@pytest.fixture
def mock_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        readiness,
        "inspect_host",
        lambda: HostChecks(
            doctor.Finding("Docker", "PASS", "test"),
            doctor.Finding("AMD devices", "PASS", "test"),
            "now",
        ),
    )
    monkeypatch.setattr(
        doctor,
        "inspect_command",
        lambda *args: doctor.Finding(
            "Image",
            "PASS",
            "sha256:" + "a" * 64,
        ),
    )
    monkeypatch.setattr(recipe_preparation, "_build_label", lambda _: None)
    monkeypatch.setattr(
        doctor,
        "radiance_device",
        lambda: RadianceDevice(Path("/dev/dri/renderD130"), "GPU-0000000000000001", (1000,)),
    )


def test_check_prepared_reports_missing_receipt_for_present_model(
    recipe: Recipe, roots: tuple[Path, Path]
) -> None:
    _, models = roots
    put_local_model(models)

    finding = doctor.check_prepared(recipe, models)

    assert finding.status == "FAIL"
    assert finding.code == "missing"
    assert "receipt" in finding.detail


def test_check_prepared_reports_unavailable_for_permission_error(
    recipe: Recipe,
    roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, models = roots

    def inaccessible(*_args: object, **_kwargs: object) -> Path:
        raise PermissionError("Permission denied")

    monkeypatch.setattr(doctor, "inspect_model", inaccessible)
    assert doctor.check_prepared(recipe, models).code == "unavailable"


@pytest.mark.usefixtures("mock_host")
def test_inspect_recipe_blocks_invalid_radiance_bytes(
    recipe: Recipe, roots: tuple[Path, Path]
) -> None:
    _, models = roots
    put_local_model(models, b"wrong size")

    findings = {
        finding.id: finding for finding in readiness.inspect_recipe(recipe, models).findings
    }

    assert findings["runtime"].status == "ready"
    assert findings["models"].status == "blocked"
    assert "size" in findings["models"].detail


@pytest.mark.usefixtures("mock_host")
def test_plan_recipe_preparation_approves_only_exact_missing_radiance_bytes(
    recipe: Recipe, roots: tuple[Path, Path]
) -> None:
    _, models = roots

    plan = recipe_preparation.plan_recipe_preparation(recipe, models)

    assert not plan.blockers
    assert plan.stages == (
        recipe_preparation.PreparationStep(
            "radiance-model",
            network=True,
            peak_bytes=len(PAYLOAD),
            files=(RELATIVE,),
        ),
    )
    assert not models.exists()


@pytest.mark.usefixtures("mock_host")
def test_prepare_recipe_runs_guarded_host_stage_for_unrecorded_radiance_file(
    recipe: Recipe,
    roots: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    _, models = roots
    local = put_local_model(models)
    plan = recipe_preparation.plan_recipe_preparation(recipe, models)
    assert plan.stages == (recipe_preparation.PreparationStep("radiance-model"),)

    record, state = recipe_preparation.prepare_recipe(plan, prefix=tmp_path / "prefix")

    assert state == "ready"
    assert record is not None
    [stage] = record.stages
    assert stage.name == "radiance-model"
    assert stage.verified
    assert stage.container is None
    assert radiance.inspect_model(recipe.directory, models) == local


def test_inspect_model_does_not_hash_weights_with_current_receipt(
    roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe, models = roots
    model = put_local_model(models)
    prepare(roots)

    def no_hash(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Unexpected weight hash during inspection")

    monkeypatch.setattr(radiance, "_checksum", no_hash)
    assert radiance.inspect_model(recipe, models) == model


def test_prepare_model_disallows_receipt_bound_to_another_lock(roots: tuple[Path, Path]) -> None:
    recipe, models = roots
    put_local_model(models)
    prepare(roots)
    receipt = radiance.receipt_path(recipe, models)
    original = receipt.read_bytes()
    lock = recipe / "config/models.lock.json"
    lock.write_text(lock.read_text() + "\n")

    with pytest.raises(ValueError, match="Invalid Radiance preparation receipt"):
        prepare(roots)

    assert receipt.read_bytes() == original


def test_prepare_model_rejects_payload_changed_after_hash_before_receipt(
    roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipe, models = roots
    path = put_local_model(models)
    checksum = radiance._checksum
    changed = b"x" * len(PAYLOAD)

    def checksum_then_replace(
        read: Callable[[int], bytes],
        model: radiance.RadianceModel,
        *,
        check_cancel: Callable[[], None],
    ) -> None:
        checksum(read, model, check_cancel=check_cancel)
        path.unlink()
        path.write_bytes(changed)

    monkeypatch.setattr(radiance, "_checksum", checksum_then_replace)
    with pytest.raises(ValueError, match="changed during verification"):
        prepare(roots)

    assert path.read_bytes() == changed
    assert not radiance.receipt_path(recipe, models).exists()


def test_check_configuration_rejects_hugging_face_model_reference(recipe: Recipe) -> None:
    native = recipe.directory / "config/radiance.yaml"
    native.write_text(native.read_text().replace(f"/models/{RELATIVE}", REPOSITORY))

    finding = doctor.check_configuration(recipe)

    assert finding.status == "FAIL"
    assert finding.code == "invalid"
    assert "pinned local" in finding.detail


@pytest.mark.usefixtures("mock_host")
@pytest.mark.parametrize("count", [0, 2])
def test_inspect_recipe_blocks_ambiguous_or_absent_radiance_device(
    recipe: Recipe,
    roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    count: int,
) -> None:
    _, models = roots

    def select_device() -> RadianceDevice:
        raise ValueError(f"Radiance requires one AMD gfx1201 device; found {count}")

    monkeypatch.setattr(doctor, "radiance_device", select_device)
    devices = next(
        item for item in readiness.inspect_recipe(recipe, models).findings if item.id == "devices"
    )

    assert devices.status == "blocked"
    assert f"found {count}" in devices.detail


def test_diagnose_reports_unavailable_radiance_topology_when_access_is_denied(
    recipe: Recipe,
    roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, models = roots

    def access_topology() -> RadianceDevice:
        raise PermissionError("Cannot read KFD topology")

    monkeypatch.setattr(doctor, "radiance_device", access_topology)
    monkeypatch.setattr(
        doctor, "inspect_command", lambda *args: doctor.Finding("Docker", "FAIL", "test")
    )

    devices = next(
        finding for finding in doctor.diagnose(recipe, models) if finding.name == "Radiance device"
    )

    assert devices.status == "FAIL"
    assert devices.code == "unavailable"


def test_inventory_removal_keeps_shared_radiance_weights_outside_recipe_scope(
    roots: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    recipe, models = roots
    payload = put_local_model(models)
    prepare(roots)

    inventory = inventory_removal(tmp_path / "prefix", models, RECIPE)

    assert not inventory.blockers
    receipt = radiance.receipt_path(recipe, models)
    assert any(receipt.is_relative_to(artifact.path) for artifact in inventory.artifacts)
    assert all(not payload.is_relative_to(artifact.path) for artifact in inventory.artifacts)
    assert models / "models" in inventory.shared

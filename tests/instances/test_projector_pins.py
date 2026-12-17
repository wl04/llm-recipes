import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.profiles.portable import export_profile
from llm_recipes.domain.contracts import Problem, Reason, canonical
from tests.instances.external import External
from tests.instances.test_cli import call
from tests.instances.test_prepare import selected

PIN = PinnedFile("vision.gguf", "https://example.invalid/locked/vision.gguf", 123, "b" * 64)


def manifest(path: Path, *files: PinnedFile) -> Path:
    path.write_text(canonical({"schema": 1, "files": [asdict(file) for file in files]}))
    return path


def test_pin_projector_binds_only_metadata_and_exports_only_hash_and_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run, pinned=True)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: backend)
    path = manifest(tmp_path / "pin.json", PIN)
    before = backend.jobs.recent()
    directory = backend.store.roots.data / "blobs"
    cached = set(directory.iterdir())

    key = call(tmp_path, "models", "pin-projector", str(path))["id"]
    assert call(tmp_path, "models", "pin-projector", str(path))["id"] == key
    path.unlink()
    call(
        tmp_path,
        "profiles",
        "edit",
        profile.id,
        "--revision",
        "1",
        "--assets",
        json.dumps({"projector": key}),
    )

    rows = backend.editor().choices("projector")
    (choice,) = [r for r in rows if r.key == key]
    assert PIN.sha256 in choice.summary
    assert PIN.url in choice.summary
    assert key not in {
        r.key for role in ("model", "mtp", "draft") for r in backend.editor().choices(role)
    }
    content = export_profile(backend.profiles(), profile.id)
    assert json.loads(content)["assets"]["projector"] == [{"sha256": PIN.sha256, "size": 123}]
    assert key.encode() not in content
    assert PIN.url.encode() not in content
    assert backend.jobs.recent() == before
    assert not run.effects
    assert set(directory.iterdir()) == cached


def test_pin_projector_refuses_changed_manifest_without_creating_a_selection(
    tmp_path: Path,
) -> None:
    backend, _ = selected(tmp_path, External())
    models = backend.editor().materials.models
    path = manifest(tmp_path / "pin.json", PIN)
    observed = models.manifest(path)
    manifest(path, replace(PIN, sha256="c" * 64))

    with pytest.raises(Problem) as error:
        models.pin_projector(path, expected=observed)

    assert error.value.reason == Reason.CHANGED
    assert backend.editor().choices("projector") == backend.editor().choices("model")


@pytest.mark.parametrize(
    "files",
    [(replace(PIN, name="other.bin"),), (PIN, replace(PIN, name="x.gguf", sha256="a" * 64))],
)
def test_pin_projector_refuses_other_formats_or_multiple_files(
    tmp_path: Path, files: tuple[PinnedFile, ...]
) -> None:
    backend, _ = selected(tmp_path, External())
    models = backend.editor().materials.models

    with pytest.raises(Problem) as error:
        models.pin_projector(manifest(tmp_path / "pin.json", *files))

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize("role", ["model", "mtp", "draft"])
def test_save_refuses_projector_pin_as_unrelated_input(tmp_path: Path, role: str) -> None:
    backend, profile = selected(tmp_path, External())
    models = backend.editor().materials.models
    key = models.pin_projector(manifest(tmp_path / "pin.json", PIN))
    draft = (
        replace(profile.draft, model=key)
        if role == "model"
        else replace(profile.draft, assets=((role, key),))
    )

    with pytest.raises(Problem) as error:
        backend.profiles().edit(profile.id, 1, draft)

    assert error.value.reason == Reason.INVALID
    assert backend.profiles().get(profile.id) == profile

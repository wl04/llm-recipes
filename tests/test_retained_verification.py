import json
import shutil
from pathlib import Path

import pytest
from removal_safety import plan_removal
from retained_artifacts import materialize
from retained_verification import bind_retained_transfers
from runtime_selection_fixtures import selection_record

pytestmark = pytest.mark.usefixtures("owner_only_umask")

_PAYLOAD = b"payload"
_DIGEST = "239f59ed55e737c77147cf55ad0c1b030b6d7ee748a7426952f9b852d5a935e5"


def _checkout(root: Path, runtime: str, model_lock: dict[str, object]) -> None:
    config = root / "recipes/beta/config"
    config.mkdir(parents=True)
    base = runtime.split("/", 1)[0]
    adapter, engine = {
        "exllamav3-tabbyapi": ("tabbyapi", "exllamav3"),
        "strata": ("strata", "strata"),
        "comfyui": ("comfyui", "comfyui"),
    }[base]
    manifest: dict[str, object] = {"runtime": runtime, "port": 8188}
    if adapter != "comfyui":
        manifest.update(context=4096, draft="off", vision="off")
    (config / "launch.json").write_text(json.dumps(manifest))
    (config / "models.lock.json").write_text(json.dumps(model_lock))
    directory = root / "runtimes" / runtime
    (directory / "container").mkdir(parents=True)
    scripts = root / "runtimes" / base / "scripts"
    scripts.mkdir()
    for entry in ("serve.py", "prepare_models.py"):
        (scripts / entry).write_text("# --runtime-pin")
    (directory / "runtime.json").write_text(
        json.dumps({"adapter": adapter, "engine": engine, "image": "recipes/test:v1"})
    )
    (directory / "container/versions.lock.json").write_text('{"architecture": "test"}')


def _verified_adoption(prefix: Path, checkout: Path, models: Path, adopted: Path) -> None:
    shutil.copytree(checkout, prefix / "app")
    stack = selection_record(prefix, "beta", models, adopted)
    (prefix / "selections").mkdir()
    (prefix / "selections/beta.json").write_text(json.dumps(stack.record()))


def _comfyui_lock(digest: str = _DIGEST) -> dict[str, object]:
    return {
        "repository": "models/example",
        "revision": "a" * 40,
        "filename": "model.safetensors",
        "size_bytes": 7,
        "sha256": digest,
    }


def _dependency(models: Path, destination: str, *, payload: bytes = _PAYLOAD) -> Path:
    donor = models / "recipes/alpha/donor-blob"
    donor.parent.mkdir(parents=True)
    donor.write_bytes(payload)
    link = models / destination
    link.parent.mkdir(parents=True)
    link.symlink_to(donor)
    return link


@pytest.mark.parametrize("runtime", ["comfyui", "strata", "exllamav3-tabbyapi"])
def test_bind_retained_transfers_verifies_staged_bytes_against_applicable_recipe(
    tmp_path: Path, runtime: str
) -> None:
    prefix, checkout, models = (tmp_path / name for name in ("prefix", "checkout", "models"))
    exl3_target = {
        "repo_id": "owner/model",
        "revision": "a" * 40,
        "directory": "target",
        "files": ["config.json", "model.safetensors"],
    }
    lock: dict[str, object]
    if runtime == "strata":
        lock = {
            "model_id": "test-model",
            "files": [{"path": "vision-original.gguf", "size_bytes": 5, "sha256": "0" * 64}],
            "projector": {
                "source": "vision-original.gguf",
                "model_id": "test-projector",
                "path": "projectors/vision.gguf",
                "size_bytes": 7,
                "sha256": _DIGEST,
            },
        }
        relative = "prepared/projectors/vision.gguf"
    elif runtime == "exllamav3-tabbyapi":
        lock = {"target": exl3_target}
        relative = "target/model.safetensors"
    else:
        lock = _comfyui_lock()
        relative = "models/checkpoints/model.safetensors"
    _checkout(checkout, runtime, lock)
    bad_manifest = checkout / "recipes/unrelated/config/launch.json"
    bad_manifest.parent.mkdir(parents=True)
    bad_manifest.write_text("broken, out of scope")
    link = _dependency(models, f"recipes/beta/{relative}")
    if runtime == "exllamav3-tabbyapi":
        (link.parent / "prepared.json").write_text(
            json.dumps(
                {
                    "source": exl3_target,
                    "sha256": {"config.json": "0" * 64, "model.safetensors": _DIGEST},
                }
            )
        )
    plan = plan_removal(prefix, models, "alpha")

    (proof,) = bind_retained_transfers(plan, checkout, trial_registries=())
    materialize(proof.transfer, verify=proof.verify, allow_copy=True)

    assert not link.is_symlink()
    assert link.read_bytes() == _PAYLOAD
    assert proof.transfer.source.read_bytes() == _PAYLOAD


def test_bind_retained_transfers_selects_versioned_exl3_draft_without_unrelated_receipts(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = (tmp_path / name for name in ("prefix", "checkout", "models"))
    adopted = tmp_path / "candidate"
    target = {
        "repo_id": "owner/target",
        "revision": "a" * 40,
        "directory": "target",
        "files": ["config.json", "model.safetensors"],
    }
    draft = {**target, "repo_id": "owner/draft", "directory": "draft-source"}
    lock: dict[str, object] = {
        "target": target,
        "draft": draft,
        "conversion": {"directory": "draft", "arguments": ["-b", "3.0"]},
    }
    _checkout(checkout, "exllamav3-tabbyapi", lock)
    _checkout(adopted, "exllamav3-tabbyapi/releases/v1", lock)
    _verified_adoption(prefix, checkout, models, adopted)
    link = _dependency(models, "recipes/beta/prepared/v1/draft/model.safetensors")
    (link.parent / "prepared.json").write_text(
        json.dumps(
            {
                "source": draft,
                "build": {"architecture": "test"},
                "arguments": ["-b", "3.0"],
                "sha256": {"config.json": "0" * 64, "model.safetensors": _DIGEST},
            }
        )
    )
    plan = plan_removal(prefix, models, "alpha")

    (proof,) = bind_retained_transfers(plan, checkout, trial_registries=())
    materialize(proof.transfer, verify=proof.verify, allow_copy=True)

    assert not link.is_symlink()
    assert link.read_bytes() == _PAYLOAD


def test_bind_retained_transfers_rejects_conflicting_target_inventory_from_adopted_draft(
    tmp_path: Path,
) -> None:
    prefix, checkout, models = (tmp_path / name for name in ("prefix", "checkout", "models"))
    adopted = tmp_path / "candidate"
    target = {
        "repo_id": "owner/target",
        "revision": "a" * 40,
        "directory": "target",
        "files": ["config.json", "model.safetensors"],
    }
    draft = {**target, "repo_id": "owner/draft", "directory": "draft-source"}
    lock: dict[str, object] = {
        "target": target,
        "draft": draft,
        "conversion": {"directory": "draft", "arguments": ["-b", "3.0"]},
    }
    _checkout(checkout, "exllamav3-tabbyapi", lock)
    _checkout(adopted, "exllamav3-tabbyapi/releases/v1", lock)
    _verified_adoption(prefix, checkout, models, adopted)
    link = _dependency(models, "recipes/beta/target/model.safetensors")
    hashes = {"config.json": "0" * 64, "model.safetensors": _DIGEST}
    (link.parent / "prepared.json").write_text(json.dumps({"source": target, "sha256": hashes}))
    converted = models / "recipes/beta/prepared/v1/draft"
    converted.mkdir(parents=True)
    (converted / "prepared.json").write_text(
        json.dumps(
            {
                "source": draft,
                "target": target,
                "build": {"architecture": "test"},
                "arguments": ["-b", "3.0"],
                "sha256": hashes,
                "target_inventory": {
                    "model.safetensors": {"size": 8, "mtime_ns": 0, "sha256": _DIGEST},
                    "config.json": {"size": 2, "mtime_ns": 0, "sha256": "0" * 64},
                },
            }
        )
    )
    plan = plan_removal(prefix, models, "alpha")

    with pytest.raises(ValueError, match="Retained file size differs from planned payload"):
        bind_retained_transfers(plan, checkout, trial_registries=())

    assert link.is_symlink()


def test_bind_retained_transfers_refuses_unverified_adopted_recipe(tmp_path: Path) -> None:
    prefix, checkout, models = (tmp_path / name for name in ("prefix", "checkout", "models"))
    adopted = tmp_path / "candidate"
    _checkout(checkout, "comfyui", _comfyui_lock())
    _checkout(adopted, "comfyui", _comfyui_lock("0" * 64))
    (prefix / "selections").mkdir(parents=True)
    (prefix / "selections/beta.json").write_text(json.dumps([str(adopted)]))
    link = _dependency(models, "recipes/beta/models/checkpoints/model.safetensors")
    plan = plan_removal(prefix, models, "alpha")

    with pytest.raises(ValueError, match="Unverified local runtime selection"):
        bind_retained_transfers(plan, checkout, trial_registries=())

    assert link.is_symlink()


@pytest.mark.parametrize(
    "scope", ["comfyui-trials/v1/beta", "comfyui-backups/v1/beta", "projectors"]
)
def test_bind_retained_transfers_fails_closed_without_authority_for_scope(
    tmp_path: Path, scope: str
) -> None:
    prefix, checkout, models = (tmp_path / name for name in ("prefix", "checkout", "models"))
    _checkout(checkout, "comfyui", _comfyui_lock())
    link = _dependency(models, f"{scope}/model.safetensors")
    plan = plan_removal(prefix, models, "alpha")

    with pytest.raises(ValueError, match="Cannot establish retained transfer authority"):
        bind_retained_transfers(plan, checkout, trial_registries=())

    assert link.is_symlink()

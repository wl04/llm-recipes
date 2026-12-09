import json
from pathlib import Path

import pytest
from retained_artifacts import materialize, plan_preservation, verify_transfer_inventory
from retained_contracts import comfyui_claims

_PAYLOAD_SHA256 = "239f59ed55e737c77147cf55ad0c1b030b6d7ee748a7426952f9b852d5a935e5"


def _checkpoint(filename: str, digest: str = _PAYLOAD_SHA256) -> dict[str, object]:
    return {
        "repository": "models/example",
        "revision": "a" * 40,
        "filename": filename,
        "size_bytes": 7,
        "sha256": digest,
    }


def _locks(recipe: Path, smoke: dict[str, object], *workflow_assets: dict[str, object]) -> None:
    config = recipe / "config"
    workflows = config / "workflows"
    workflows.mkdir(parents=True)
    (config / "models.lock.json").write_text(json.dumps(smoke))
    if workflow_assets:
        (workflows / "demo.lock.json").write_text(json.dumps(workflow_assets))


@pytest.mark.parametrize("payload", [b"payload", b"notgood"])
def test_comfyui_claims_verify_staged_asset_by_its_consumer_path(
    tmp_path: Path, payload: bytes
) -> None:
    recipe = tmp_path / "selected"
    _locks(recipe, _checkpoint("smoke.safetensors"), _checkpoint("vae/demo.safetensors"))
    models = tmp_path / "models"
    donor = models / "donor"
    donor.mkdir(parents=True)
    source = donor / "arbitrary-name.safetensors"
    source.write_bytes(payload)
    consumer = models / "consumer"
    link = consumer / "models/vae/demo.safetensors"
    link.parent.mkdir(parents=True)
    link.symlink_to(source)
    (transfer,) = plan_preservation(models, (donor,)).transfers

    claims = comfyui_claims((recipe,))

    assert claims == {
        "models/checkpoints/smoke.safetensors": {"size": 7, "sha256": _PAYLOAD_SHA256},
        "models/vae/demo.safetensors": {"size": 7, "sha256": _PAYLOAD_SHA256},
    }

    def verify(staged: Path) -> None:
        verify_transfer_inventory(transfer, staged, consumer, claims)

    if payload == b"payload":
        materialize(transfer, verify=verify, allow_copy=True)
        assert not link.is_symlink()
        assert link.read_bytes() == b"payload"
    else:
        with pytest.raises(ValueError, match="checksum mismatch"):
            materialize(transfer, verify=verify, allow_copy=True)
        assert link.readlink() == source
        assert source.read_bytes() == b"notgood"


@pytest.mark.parametrize("conflict", ["workflow", "selection"])
def test_comfyui_claims_reject_conflicting_pins_for_one_path(tmp_path: Path, conflict: str) -> None:
    base = tmp_path / "base"
    candidate = tmp_path / "candidate"
    original = _checkpoint("smoke.safetensors")
    changed = _checkpoint("smoke.safetensors", "0" * 64)
    recipes: tuple[Path, ...]
    if conflict == "workflow":
        _locks(base, original, changed)
        recipes = (base,)
    else:
        _locks(base, original, original)
        _locks(candidate, changed)
        recipes = (base, candidate)

    with pytest.raises(ValueError, match=r"Conflicting retained claims.*smoke\.safetensors"):
        comfyui_claims(recipes)


def test_comfyui_claims_reject_redirected_workflow_lock(tmp_path: Path) -> None:
    recipe = tmp_path / "selected"
    _locks(recipe, _checkpoint("smoke.safetensors"))
    external = tmp_path / "demo.lock.json"
    external.write_text(json.dumps([_checkpoint("demo.safetensors")]))
    (recipe / "config/workflows/demo.lock.json").symlink_to(external)

    with pytest.raises(ValueError, match="Redirected ComfyUI lock"):
        comfyui_claims((recipe,))


def test_comfyui_claims_reject_workflow_directory_with_dangling_redirect(tmp_path: Path) -> None:
    recipe = tmp_path / "selected"
    _locks(recipe, _checkpoint("smoke.safetensors"))
    workflows = recipe / "config/workflows"
    workflows.rmdir()
    workflows.symlink_to("missing/../workflows", target_is_directory=True)

    with pytest.raises(ValueError, match="Not a real ComfyUI workflow directory"):
        comfyui_claims((recipe,))

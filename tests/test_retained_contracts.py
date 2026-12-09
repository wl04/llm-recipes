import json
from pathlib import Path

import pytest
from launcher import Recipe
from model_artifacts import FileClaim
from retained_artifacts import materialize, plan_preservation, verify_transfer_inventory
from retained_contracts import comfyui_claims, exl3_claims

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

    expected: dict[str, FileClaim] = {
        "models/checkpoints/smoke.safetensors": {"size": 7, "sha256": _PAYLOAD_SHA256},
        "models/vae/demo.safetensors": {"size": 7, "sha256": _PAYLOAD_SHA256},
    }
    assert claims == expected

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


_EXL3_SOURCE = {
    "repo_id": "models/example",
    "revision": "a" * 40,
    "directory": "target",
    "files": ["config.json", "model.safetensors"],
}
_EXL3_BUILD = {"gpu_arch": "gfx1201"}


def _exl3_selection(root: Path) -> Recipe:
    recipe = root / "recipes/retained"
    runtime = root / "runtimes/exllamav3-tabbyapi/releases/v1"
    (recipe / "config").mkdir(parents=True)
    (runtime / "container").mkdir(parents=True)
    (recipe / "config/models.lock.json").write_text(
        json.dumps(
            {
                "target": _EXL3_SOURCE,
                "draft": {**_EXL3_SOURCE, "directory": "draft-source"},
                "conversion": {"directory": "converted", "arguments": ["-b", "3.0"]},
            }
        )
    )
    (runtime / "container/versions.lock.json").write_text(json.dumps(_EXL3_BUILD))
    return Recipe(
        "retained",
        recipe,
        "exllamav3-tabbyapi/v1",
        runtime,
        "tabbyapi",
        "exllamav3",
        "image",
        5000,
        4096,
        "off",
        "off",
    )


@pytest.mark.parametrize("payload", [b"payload", b"notgood"])
def test_exl3_claims_verify_staged_target_without_inventing_size_or_mtime(
    tmp_path: Path, payload: bytes
) -> None:
    recipe = _exl3_selection(tmp_path / "checkout")
    models = tmp_path / "models"
    donor = models / "donor"
    donor.mkdir(parents=True)
    source = donor / "model.safetensors"
    source.write_bytes(payload)
    consumer = models / "retained"
    target = consumer / "target"
    target.mkdir(parents=True)
    (target / "prepared.json").write_text(
        json.dumps(
            {
                "source": _EXL3_SOURCE,
                "sha256": {"config.json": "0" * 64, "model.safetensors": _PAYLOAD_SHA256},
            }
        )
    )
    link = target / "model.safetensors"
    link.symlink_to(source)
    (transfer,) = plan_preservation(models, (donor,)).transfers

    claims = exl3_claims(recipe, consumer, "target")

    expected: FileClaim = {"sha256": _PAYLOAD_SHA256}
    assert claims["target/model.safetensors"] == expected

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


@pytest.mark.parametrize("mismatch", [None, "build", "arguments", "target", "inventory"])
def test_exl3_claims_require_versioned_converted_draft_receipt_to_match_selection(
    tmp_path: Path, mismatch: str | None
) -> None:
    recipe = _exl3_selection(tmp_path / "checkout")
    consumer = tmp_path / "retained"
    converted = consumer / "prepared/v1/converted"
    converted.mkdir(parents=True)
    receipt: dict[str, object] = {
        "source": {**_EXL3_SOURCE, "directory": "draft-source"},
        "build": _EXL3_BUILD,
        "arguments": ["-i", "/original", "-b", "3.0"],
        "target": _EXL3_SOURCE,
        "sha256": {"config.json": "0" * 64, "model.safetensors": _PAYLOAD_SHA256},
        "inventory": {
            "model.safetensors": {"size": 7, "mtime_ns": 0, "sha256": _PAYLOAD_SHA256},
            "config.json": {"size": 2, "mtime_ns": 0, "sha256": "0" * 64},
        },
    }
    if mismatch is not None:
        receipt[mismatch] = {
            "build": {},
            "arguments": ["-b", "4.0"],
            "target": {},
            "inventory": {
                "config.json": {"size": 2, "mtime_ns": 0, "sha256": "b" * 64},
                "model.safetensors": {"size": 7, "mtime_ns": 0, "sha256": _PAYLOAD_SHA256},
            },
        }[mismatch]
    (converted / "prepared.json").write_text(json.dumps(receipt))

    if mismatch is None:
        claims = exl3_claims(recipe, consumer, "converted")

        expected: dict[str, FileClaim] = {
            "prepared/v1/converted/config.json": {"size": 2, "sha256": "0" * 64},
            "prepared/v1/converted/model.safetensors": {"size": 7, "sha256": _PAYLOAD_SHA256},
        }
        assert claims == expected
    else:
        with pytest.raises(ValueError, match="EXL3"):
            exl3_claims(recipe, consumer, "converted")


@pytest.mark.parametrize("use_draft_source", [True, False])
def test_exl3_claims_bind_downloaded_draft_to_its_own_source_lock(
    tmp_path: Path, use_draft_source: bool
) -> None:
    recipe = _exl3_selection(tmp_path / "checkout")
    consumer = tmp_path / "retained"
    draft = consumer / "draft-source"
    draft.mkdir(parents=True)
    (draft / "prepared.json").write_text(
        json.dumps(
            {
                "source": {**_EXL3_SOURCE, "directory": "draft-source"}
                if use_draft_source
                else _EXL3_SOURCE,
                "sha256": {"config.json": "0" * 64, "model.safetensors": _PAYLOAD_SHA256},
            }
        )
    )

    if use_draft_source:
        claims = exl3_claims(recipe, consumer, "draft")

        assert set(claims) == {"draft-source/config.json", "draft-source/model.safetensors"}
    else:
        with pytest.raises(ValueError, match="EXL3 source lock differs from receipt"):
            exl3_claims(recipe, consumer, "draft")


def test_exl3_claims_refuse_receipt_inside_a_donor_directory(tmp_path: Path) -> None:
    recipe = _exl3_selection(tmp_path / "checkout")
    consumer, donor = tmp_path / "retained", tmp_path / "donor"
    consumer.mkdir()
    donor.mkdir()
    (donor / "prepared.json").write_text(
        json.dumps(
            {
                "source": _EXL3_SOURCE,
                "sha256": {"config.json": "0" * 64, "model.safetensors": _PAYLOAD_SHA256},
            }
        )
    )
    (consumer / "target").symlink_to(donor, target_is_directory=True)

    with pytest.raises(ValueError, match="Redirected EXL3 receipt"):
        exl3_claims(recipe, consumer, "target")

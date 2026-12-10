import json
from pathlib import Path
from typing import Literal

import pytest
from launcher import Recipe
from model_artifacts import FileClaim
from retained_artifacts import materialize, plan_preservation, verify_transfer_inventory
from retained_contracts import comfyui_claims, exl3_claims, strata_claims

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


_STRATA_MTP_LOCK = {
    "repository": "models/draft",
    "revision": "c" * 40,
    "expert_quantization": "q2_0",
}
_STRATA_TENSORS = {"layer.safetensors": "d" * 64}
_STRATA_MTP_INPUTS = {**_STRATA_MTP_LOCK, "tensors": _STRATA_TENSORS}
_STRATA_LOCK = {
    "model_id": "example-model",
    "repository": "models/example",
    "revision": "a" * 40,
    "files": [
        {"path": "part/model.gguf", "size_bytes": 7, "sha256": _PAYLOAD_SHA256},
        {"path": "vision-original.gguf", "size_bytes": 5, "sha256": "a" * 64},
    ],
    "pack": {"directory": "iq4_xs"},
    "mtp": _STRATA_MTP_LOCK,
    "projector": {
        "source": "vision-original.gguf",
        "model_id": "example-projector",
        "path": "projectors/vision.gguf",
        "size_bytes": 4,
        "sha256": "b" * 64,
    },
}
_STRATA_BUILD = {"architecture": "gfx1201"}
_STRATA_PACK_INPUTS = {
    "shards": [
        {
            "repository": "models/example",
            "revision": "a" * 40,
            "path": "part/model.gguf",
            "size_bytes": 7,
            "sha256": _PAYLOAD_SHA256,
        }
    ],
    "options": {"directory": "iq4_xs", "compat_bf16": False},
}


def _strata_selection(root: Path) -> Recipe:
    recipe = root / "recipes/retained"
    runtime = root / "runtimes/strata/releases/v1"
    (recipe / "config").mkdir(parents=True)
    (runtime / "container").mkdir(parents=True)
    (recipe / "config/models.lock.json").write_text(json.dumps(_STRATA_LOCK))
    (runtime / "container/versions.lock.json").write_text(json.dumps(_STRATA_BUILD))
    return Recipe(
        "retained",
        recipe,
        "strata/v1",
        runtime,
        "strata",
        "strata",
        "image",
        5000,
        4096,
        "off",
        "off",
    )


def test_strata_claims_distinguish_shards_original_and_prepared_projectors(tmp_path: Path) -> None:
    recipe = _strata_selection(tmp_path / "checkout")

    claims = strata_claims(recipe, tmp_path / "models", "weights")

    expected: dict[str, FileClaim] = {
        "models/example-model/part/model.gguf": {"size": 7, "sha256": _PAYLOAD_SHA256},
        "models/example-projector/vision-original.gguf": {"size": 5, "sha256": "a" * 64},
        "recipes/retained/prepared/projectors/vision.gguf": {"size": 4, "sha256": "b" * 64},
    }
    assert claims == expected


@pytest.mark.parametrize(
    ("component", "path"),
    [
        ("pack", "packs/iq4_xs/model.gguf"),
        ("mtp", "mtp/rt/model.gguf"),
        ("mtp_gguf", "mtp/mtp-q2_0.gguf"),
    ],
)
def test_strata_claims_bind_generated_inventory_to_version_and_component(
    tmp_path: Path, component: Literal["pack", "mtp", "mtp_gguf"], path: str
) -> None:
    recipe = _strata_selection(tmp_path / "checkout")
    models = tmp_path / "models"
    prepared = models / "recipes/retained/prepared/v1"
    prepared.mkdir(parents=True)
    (prepared / "prepared.json").write_text(
        json.dumps(
            {
                "models": {key: value for key, value in _STRATA_LOCK.items() if key != "projector"},
                "image": _STRATA_BUILD,
                "artifact_schema": 1,
            }
        )
    )
    (prepared / "artifacts.json").write_text(
        json.dumps(
            {
                "schema": 1,
                component: {
                    "inputs": _STRATA_PACK_INPUTS if component == "pack" else _STRATA_MTP_INPUTS,
                    "producer": {"architecture": _STRATA_BUILD["architecture"], "revision": "old"},
                    "files": {
                        Path(path).name: {"size": 7, "mtime_ns": 0, "sha256": _PAYLOAD_SHA256}
                    },
                },
            }
        )
    )

    claims = strata_claims(recipe, models, component, mtp_tensors=_STRATA_TENSORS)

    expected: dict[str, FileClaim] = {
        f"recipes/retained/prepared/v1/{path}": {"size": 7, "sha256": _PAYLOAD_SHA256},
    }
    assert claims == expected


@pytest.mark.parametrize(
    "unbound",
    [
        "build",
        "models",
        "legacy",
        "absent",
        "escaped",
        "foreign inputs",
        "wrong intermediate",
        "foreign tensors",
        "missing tensors",
    ],
)
def test_strata_claims_refuse_generated_payload_without_matching_file_claims(
    tmp_path: Path, unbound: str
) -> None:
    recipe = _strata_selection(tmp_path / "checkout")
    models = tmp_path / "models"
    prepared = models / "recipes/retained/prepared/v1"
    prepared.mkdir(parents=True)
    owner: dict[str, object] = {
        "models": {key: value for key, value in _STRATA_LOCK.items() if key != "projector"},
        "image": _STRATA_BUILD,
        "artifact_schema": 1,
    }
    if unbound == "build":
        owner["image"] = {}
    elif unbound == "models":
        owner["models"] = {}
    elif unbound == "legacy":
        del owner["artifact_schema"]
    (prepared / "prepared.json").write_text(json.dumps(owner))
    component: Literal["mtp_gguf", "pack"] = (
        "mtp_gguf"
        if unbound in {"wrong intermediate", "foreign tensors", "missing tensors"}
        else "pack"
    )
    if unbound != "absent":
        name = "../model.gguf" if unbound == "escaped" else "model.gguf"
        if unbound in {"foreign tensors", "missing tensors"}:
            name = "mtp-q2_0.gguf"
        (prepared / "artifacts.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    component: {
                        "inputs": (
                            _STRATA_MTP_INPUTS
                            if component == "mtp_gguf"
                            else {}
                            if unbound == "foreign inputs"
                            else _STRATA_PACK_INPUTS
                        ),
                        "files": {name: {"size": 7, "mtime_ns": 0, "sha256": _PAYLOAD_SHA256}},
                    },
                }
            )
        )

    tensors = None if unbound == "missing tensors" else _STRATA_TENSORS
    if unbound == "foreign tensors":
        tensors = {"layer.safetensors": "e" * 64}
    with pytest.raises(ValueError, match="Strata"):
        strata_claims(recipe, models, component, mtp_tensors=tensors)

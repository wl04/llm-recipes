import hashlib
import json
import os
from pathlib import Path
from typing import BinaryIO, Never

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.storage.discovery import discover_import, discover_imported
from tests.adapters.tabbyapi.fixture import write_model
from tests.models.fixtures import gguf


@pytest.mark.parametrize("explicit", [False, True])
def test_import_discovery_lists_complete_shards_without_hashing_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    paths = tuple(tmp_path / f"summit-{index + 1:05}-of-00002.gguf" for index in range(2))
    for index, path in enumerate(paths):
        path.write_bytes(gguf("tiny", shard=index, count=2, tensor=f"weight.{index}"))
    (tmp_path / "README.md").write_text("Do not import this file.")

    def forbid_hash(_stream: BinaryIO, _digest: str) -> Never:
        pytest.fail("Local import must not hash model weights")

    monkeypatch.setattr(hashlib, "file_digest", forbid_hash)

    result = discover_import(tuple(reversed(paths)) if explicit else (tmp_path,))

    assert not result.scan.blockers
    (model,) = result.scan.variants
    assert tuple(file.path for file in model.files) == tuple(map(str, paths))
    assert all(not file.sha256 for file in model.files)


def test_import_discovery_refuses_incomplete_explicit_split(tmp_path: Path) -> None:
    shard = tmp_path / "summit-00001-of-00002.gguf"
    shard.write_bytes(gguf("tiny", shard=0, count=2))

    result = discover_import((shard,))

    assert not result.scan.variants
    assert result.scan.blockers == ("Missing GGUF shards: found 1 of 2",)


def test_import_discovery_refuses_safe_tensor_shard_without_index(tmp_path: Path) -> None:
    root = write_model(tmp_path / "tabby", split=True)
    first, _ = sorted(root.glob("*.safetensors"))
    files = (*sorted(root.glob("tokenizer*.json")), root / "config.json", first)

    result = discover_import(files)

    assert not result.scan.variants
    assert result.scan.blockers == ("SafeTensors shards require a model index",)


def test_import_discovery_skips_sidecar_directory_in_gguf_folder(tmp_path: Path) -> None:
    (tmp_path / "model.gguf").write_bytes(gguf("tiny"))
    (tmp_path / "config.json").mkdir()

    result = discover_import((tmp_path,))

    assert not result.scan.blockers
    (variant,) = result.scan.variants
    assert [file.name for file in variant.files] == ["model.gguf"]


def test_import_discovery_rejects_directory_in_explicit_file_set(tmp_path: Path) -> None:
    model = tmp_path / "model.gguf"
    model.write_bytes(gguf("tiny"))
    directory = tmp_path / "config.json"
    directory.mkdir()

    with pytest.raises(Problem, match="Select distinct model files"):
        discover_import((model, directory))


def test_import_discovery_excludes_empty_rad_without_hiding_neighbor(tmp_path: Path) -> None:
    (tmp_path / "good.gguf").write_bytes(gguf("tiny"))
    incomplete = tmp_path / "unfinished.rad"
    incomplete.touch()

    result = discover_import((tmp_path,))

    (variant,) = result.scan.variants
    assert variant.files[0].name == "good.gguf"
    (exclusion,) = result.scan.blockers
    assert exclusion.startswith("Invalid RAD candidate unfinished.rad:")
    with pytest.raises(Problem) as refused:
        discover_import((incomplete,))
    assert refused.value.reason == Reason.INVALID


@pytest.mark.parametrize(
    ("failure", "reason"), [(PermissionError, Reason.DENIED), (OSError, Reason.UNAVAILABLE)]
)
def test_import_discovery_reports_access_failure_when_rad_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[OSError], reason: Reason
) -> None:
    (tmp_path / "good.gguf").write_bytes(gguf("tiny"))
    rad = tmp_path / "source.rad"
    rad.write_bytes(b"synthetic")
    open_file = os.open

    def inaccessible(path: Path, flags: int) -> int:
        if path == rad:
            raise failure("Synthetic storage failure")
        return open_file(path, flags)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", inaccessible)
        with pytest.raises(Problem) as refused:
            discover_import((tmp_path,))

    assert refused.value.reason == reason


@pytest.mark.parametrize("has_safetensors", [False, True])
def test_import_discovery_preserves_gguf_when_safetensors_config_is_invalid(
    tmp_path: Path, has_safetensors: bool
) -> None:
    root = write_model(tmp_path / "mixed") if has_safetensors else tmp_path
    (root / "model.gguf").write_bytes(gguf("tiny"))
    (root / "config.json").write_text("not model config")

    result = discover_import((root,))

    expected = ("Invalid SafeTensors candidate: Invalid JSON document",) if has_safetensors else ()
    assert result.scan.blockers == expected
    (variant,) = result.scan.variants
    assert [file.name for file in variant.files] == ["model.gguf"]


@pytest.mark.parametrize(
    "filename",
    ["broken\nrow.safetensors", "broken\x1bname.safetensors", "subdir/model.safetensors", "x.bin"],
)
def test_import_discovery_excludes_invalid_index_filename_without_hiding_neighbor(
    tmp_path: Path, filename: str
) -> None:
    root = write_model(tmp_path / "mixed")
    (root / "model.gguf").write_bytes(gguf("tiny"))
    index = root / "model.safetensors.index.json"
    index.write_text(json.dumps({"weight_map": {"weight": filename}}))

    result = discover_import((root,))

    (variant,) = result.scan.variants
    assert variant.files[0].name == "model.gguf"
    assert result.scan.blockers == (
        "Invalid SafeTensors candidate: Invalid SafeTensors shard filename in model index",
    )
    with pytest.raises(Problem, match="Invalid SafeTensors shard filename"):
        discover_import(tuple(path for path in root.iterdir() if path.suffix != ".gguf"))


def test_import_discovery_reports_printable_unicode_index_filename_when_missing(
    tmp_path: Path,
) -> None:
    source = write_model(tmp_path / "model")
    filename = "Modèle spécial.safetensors"
    (source / "model.safetensors.index.json").write_text(
        json.dumps({"weight_map": {"weight": filename}})
    )

    result = discover_import((source,))

    assert result.scan.blockers == (f"Missing safetensors shards: {filename}",)


@pytest.mark.parametrize("observed", [False, True])
def test_import_discovery_refuses_index_listing_only_part_of_split(
    tmp_path: Path, observed: bool
) -> None:
    root = write_model(tmp_path / "tabby", split=True)
    first, second = sorted(root.glob("*.safetensors"))
    index = root / "model.safetensors.index.json"
    weight_map = json.loads(index.read_text())["weight_map"]
    index.write_text(
        json.dumps({"weight_map": {k: v for k, v in weight_map.items() if v == first.name}})
    )
    second.unlink()

    result = (
        discover_imported(root, tuple((path.name, "") for path in root.iterdir()))
        if observed
        else discover_import((root,))
    )

    assert result.scan.blockers == ("Incomplete or inconsistent SafeTensors shard filenames",)


@pytest.mark.parametrize("observed", [False, True])
def test_import_discovery_refuses_empty_tokenizer(tmp_path: Path, observed: bool) -> None:
    root = write_model(tmp_path / "tabby")
    (root / "tokenizer.json").write_bytes(b"")

    result = (
        discover_imported(root, tuple((path.name, "") for path in root.iterdir()))
        if observed
        else discover_import((root,))
    )

    assert result.scan.blockers == ("Empty SafeTensors model member: tokenizer.json",)


@pytest.mark.parametrize("observed", [False, True])
def test_import_discovery_refuses_oversized_tokenizer(tmp_path: Path, observed: bool) -> None:
    root = write_model(tmp_path / "tabby")
    with (root / "tokenizer.json").open("wb") as stream:
        stream.truncate((64 << 20) + 1)

    def inspect() -> None:
        if observed:
            discover_imported(root, tuple((path.name, "") for path in root.iterdir()))
        else:
            discover_import((root,))

    with pytest.raises(Problem, match="Tokenizer file exceeds 64 MiB"):
        inspect()


def test_import_discovery_lists_each_complete_set_in_a_folder(tmp_path: Path) -> None:
    for name in ("summit", "cloud"):
        for index in range(2):
            path = tmp_path / f"{name}-{index + 1:05}-of-00002.gguf"
            path.write_bytes(gguf("tiny", shard=index, count=2, tensor=f"weight.{index}"))

    result = discover_import((tmp_path,))

    assert not result.scan.blockers
    assert [[file.name for file in model.files] for model in result.scan.variants] == [
        ["cloud-00001-of-00002.gguf", "cloud-00002-of-00002.gguf"],
        ["summit-00001-of-00002.gguf", "summit-00002-of-00002.gguf"],
    ]


def test_import_discovery_preserves_neighbor_when_snapshot_blob_is_missing(tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshots" / ("a" * 40)
    snapshot.mkdir(parents=True)
    (snapshot / "good.gguf").write_bytes(gguf("tiny"))
    stale = snapshot / "stale.gguf"
    stale.symlink_to(Path("../../blobs") / ("b" * 40))

    result = discover_import((snapshot,))

    (variant,) = result.scan.variants
    assert [file.name for file in variant.files] == ["good.gguf"]
    assert result.scan.blockers == ("Snapshot link target missing: stale.gguf",)
    with pytest.raises(Problem, match="Model source missing"):
        discover_import((stale,))


@pytest.mark.parametrize(
    "link_kind", ["invalid_blob", "moving_ref", "foreign_blob", "chained_blob"]
)
def test_import_discovery_excludes_untrusted_snapshot_links(tmp_path: Path, link_kind: str) -> None:
    revision = "main" if link_kind == "moving_ref" else "a" * 40
    snapshot = tmp_path / "snapshots" / revision
    snapshot.mkdir(parents=True)
    name = "linked.gguf" if link_kind == "invalid_blob" else "b" * 64
    blob = tmp_path / "blobs" / name
    blob.parent.mkdir()
    if link_kind == "chained_blob":
        other = blob.with_name("c" * 40)
        other.write_bytes(gguf("tiny"))
        blob.symlink_to(other.name)
    else:
        blob.write_bytes(gguf("tiny"))
    target = Path("../../blobs") / name
    if link_kind == "foreign_blob":
        outside = tmp_path / "other"
        outside.mkdir()
        (outside / name).write_bytes(gguf("tiny"))
        target = Path("../../other") / name
    (snapshot / "model.gguf").symlink_to(target)

    result = discover_import((snapshot,))

    assert not result.scan.variants
    assert any("Symbolic link" in blocker for blocker in result.scan.blockers)
    assert blob.exists()


def test_import_discovery_rejects_names_that_disagree_with_split_headers(tmp_path: Path) -> None:
    for index in range(2):
        path = tmp_path / f"summit-{index + 1:05}-of-00002.gguf"
        path.write_bytes(gguf("tiny", shard=1 - index, count=2, tensor=f"weight.{index}"))

    with pytest.raises(Problem) as error:
        discover_import((tmp_path,))

    assert error.value.reason == Reason.INVALID
    assert "filenames" in error.value.detail

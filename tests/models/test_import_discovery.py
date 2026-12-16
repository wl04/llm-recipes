import hashlib
from pathlib import Path
from typing import BinaryIO, Never

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.storage.discovery import discover_import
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


def test_import_discovery_excludes_links_to_snapshot_blobs(tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshots" / ("a" * 40)
    snapshot.mkdir(parents=True)
    blob = tmp_path / "blobs" / "linked.gguf"
    blob.parent.mkdir()
    blob.write_bytes(gguf("tiny"))
    (snapshot / blob.name).symlink_to(Path("../..") / "blobs" / blob.name)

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

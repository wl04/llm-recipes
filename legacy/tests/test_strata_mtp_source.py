import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_strata import RUNTIME, load_module

source = load_module("strata_mtp_source", RUNTIME / "scripts/mtp_source.py")
REPO = "test/model"
REV = "a" * 40
PAYLOAD = b"abcd"
HASHES = {"mtp.test": hashlib.sha256(PAYLOAD).hexdigest()}


def write_source(directory: Path, *, repository: str = REPO, revision: str = REV) -> None:
    tensors = directory / "tensors"
    tensors.mkdir(parents=True, exist_ok=True)
    (tensors / "mtp.test.bin").write_bytes(PAYLOAD)
    row = {
        "name": "mtp.test",
        "file": "tensors/mtp.test.bin",
        "shape": [2],
        "dtype": "BF16",
        "sha256": HASHES["mtp.test"],
    }
    (directory / "mtp-manifest.json").write_text(json.dumps([row]))
    inventory = {
        "repo": f"https://huggingface.co/{repository}/resolve/{revision}/",
        "tensors": [row],
    }
    (directory / "mtp-inventory.json").write_text(json.dumps(inventory))


@pytest.mark.parametrize("layout", ["recipes/old", "recipes/other/prepared/v0.2.18"])
def test_shared_source_fetches_without_importing_recipe_tensors(
    tmp_path: Path, layout: str
) -> None:
    donor = tmp_path / layout
    write_source(donor / "mtp")
    (donor / "prepared.json").write_text(
        json.dumps({"models": {"mtp": {"repository": REPO, "revision": REV}}})
    )
    fetch = Mock(side_effect=write_source)

    ready = source.shared_source(tmp_path, REPO, REV, HASHES, fetch)

    fetch.assert_called_once()
    assert (ready / "tensors/mtp.test.bin").read_bytes() == PAYLOAD
    assert not (ready / "tensors/mtp.test.bin").samefile(donor / "mtp/tensors/mtp.test.bin")


def test_shared_source_serializes_concurrent_recipes(tmp_path: Path) -> None:
    start = threading.Barrier(2)
    fetch = Mock(side_effect=write_source)

    def consume() -> Path:
        start.wait(timeout=10)
        return Path(source.shared_source(tmp_path, REPO, REV, HASHES, fetch))

    with ThreadPoolExecutor(2) as pool:
        first, second = [pool.submit(consume) for _ in range(2)]
        assert first.result() == second.result()
    fetch.assert_called_once()


def test_shared_source_keeps_interrupted_download_for_retry(tmp_path: Path) -> None:
    def interrupted(directory: Path) -> None:
        directory.mkdir()
        (directory / "in-progress").touch()
        raise OSError("connection lost")

    def resume(directory: Path) -> None:
        assert (directory / "in-progress").exists()
        write_source(directory)

    with pytest.raises(OSError, match="connection lost"):
        source.shared_source(tmp_path, REPO, REV, HASHES, interrupted)
    ready = source.shared_source(tmp_path, REPO, REV, HASHES, resume)
    assert (ready / "tensors/mtp.test.bin").read_bytes() == PAYLOAD


def test_shared_source_rejects_corruption_before_packing(tmp_path: Path) -> None:
    ready = source.shared_source(tmp_path, REPO, REV, HASHES, write_source)
    (ready / "tensors/mtp.test.bin").write_bytes(b"bad!")
    fetch = Mock()

    with pytest.raises(ValueError, match="checksum mismatch"):
        source.shared_source(tmp_path, REPO, REV, HASHES, fetch)
    fetch.assert_not_called()


def test_shared_source_refuses_unowned_candidate_stage_before_fetch(tmp_path: Path) -> None:
    pin = "b" * 64
    ready = source.cache_path(tmp_path, REPO, REV)
    partial = ready.with_name(f"{REV}.{pin}.partial")
    write_source(partial)
    fetch = Mock()

    with pytest.raises(ValueError, match="Unowned MTP source staging"):
        source.shared_source(tmp_path, REPO, REV, HASHES, fetch, stage_pin=pin)

    fetch.assert_not_called()
    assert partial.is_dir()
    assert not ready.exists()


def test_shared_source_refuses_to_publish_candidate_tensor_with_wrong_checksum(
    tmp_path: Path,
) -> None:
    def corrupt(partial: Path) -> None:
        write_source(partial)
        (partial / "tensors/mtp.test.bin").write_bytes(b"bad!")

    with pytest.raises(ValueError, match="checksum mismatch"):
        source.shared_source(tmp_path, REPO, REV, HASHES, corrupt, stage_pin="b" * 64)

    assert not source.cache_path(tmp_path, REPO, REV).exists()

import errno
from pathlib import Path

import pytest
from model_artifacts import inventory, stage_files, staged_preparation, verify_inventory


def test_stage_files_keeps_payload_after_removing_donor(tmp_path: Path) -> None:
    donor, candidate = tmp_path / "donor", tmp_path / "candidate"
    donor.mkdir()
    (donor / "weights.bin").write_bytes(b"weights")
    (donor / "index.txt").write_text("index")
    records = inventory(donor)

    staged = stage_files(donor, candidate, records)

    assert (candidate / "weights.bin").samefile(donor / "weights.bin")
    assert not (candidate / "index.txt").samefile(donor / "index.txt")
    (donor / "weights.bin").unlink()
    verify_inventory(candidate, staged, verify=True)


def test_verify_inventory_rejects_changed_bytes_when_size_is_unchanged(tmp_path: Path) -> None:
    payload = tmp_path / "weights.bin"
    payload.write_bytes(b"weights")
    records = inventory(tmp_path)
    payload.write_bytes(b"damaged")

    with pytest.raises(ValueError, match=r"checksum.*weights\.bin"):
        verify_inventory(tmp_path, records)


def test_stage_files_requires_consent_when_neither_link_nor_clone_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    donor = tmp_path / "donor"
    donor.mkdir()
    (donor / "weights.bin").write_bytes(b"weights")

    def unavailable(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr("model_artifacts.os.link", unavailable)
    monkeypatch.setattr("model_artifacts.fcntl.ioctl", unavailable)
    records = inventory(donor)

    with pytest.raises(ValueError, match=r"7 bytes.*--allow-copy"):
        stage_files(donor, tmp_path / "refused", records)
    stage_files(donor, tmp_path / "allowed", records, allow_copy=True)

    assert (tmp_path / "allowed/weights.bin").read_bytes() == b"weights"


@pytest.mark.parametrize("marker", [None, "{", '{"operation":"foreign"}'])
def test_staged_preparation_preserves_empty_partial_when_ownership_is_unproven(
    tmp_path: Path,
    marker: str | None,
) -> None:
    final = tmp_path / "prepared"
    partial = tmp_path / ".prepared.partial"
    partial.mkdir()
    if marker is not None:
        (partial / "preparing.json").write_text(marker)

    with (
        pytest.raises(ValueError, match="partial preparation"),
        staged_preparation(final, {"operation": "expected"}),
    ):
        pytest.fail("Unowned staging accepted")

    assert partial.is_dir()
    assert not final.exists()
    if marker is None:
        assert list(partial.iterdir()) == []
    else:
        assert (partial / "preparing.json").read_text() == marker


def test_staged_preparation_restarts_marker_only_partial_when_ownership_matches(
    tmp_path: Path,
) -> None:
    final = tmp_path / "prepared"
    partial = tmp_path / ".prepared.partial"
    partial.mkdir()
    (partial / "preparing.json").write_text('{"operation":"expected"}')

    with staged_preparation(final, {"operation": "expected"}) as stage:
        (stage / "weights.bin").write_bytes(b"weights")

    assert (final / "weights.bin").read_bytes() == b"weights"
    assert not partial.exists()
    assert not (final / "preparing.json").exists()


def test_verify_output_receipt_rejects_omitted_required_serving_files(tmp_path: Path) -> None:
    import json

    from model_artifacts import verify_output_receipt

    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "index.txt").write_text("index")
    (pack / "dense.bin").write_text("uncertified payload")
    manifest = {"schema": 1, "pack": {"files": inventory(pack, ["index.txt"])}}
    (tmp_path / "artifacts.json").write_text(json.dumps(manifest))

    with pytest.raises(ValueError, match=r"Unrecorded serving files: pack/dense\.bin"):
        verify_output_receipt(tmp_path, {"pack": "pack"}, verify=True, required=["pack/dense.bin"])
